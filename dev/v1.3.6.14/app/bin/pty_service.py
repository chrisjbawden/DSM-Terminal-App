#!/var/packages/dsm-terminal/target/bin/python-runtime

import argparse
import base64
import errno
import fcntl
import json
import os
import pty
import re
import select
import selectors
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import tty

DEBUG_DIR = "/tmp/dsm-terminal-pty"
STREAM_LOG = os.path.join(DEBUG_DIR, "stream-debug.log")
DEBUG_STREAM = False
TERMINAL_LOG_MAX_BYTES = 1024 * 1024
TERMINAL_LOG_QUEUE_BYTES = 2 * TERMINAL_LOG_MAX_BYTES
PTY_ECHO_WAIT_SECONDS = 0.005
ANSI_ESCAPE_RE = re.compile(r"\x1b(?:[@-Z\-_]|\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def log_terminal_event(enqueue_log, sid: str, user: str, ip: str, direction: str, data: bytes) -> None:
    text = data.decode("utf-8", errors="replace")
    text = ANSI_ESCAPE_RE.sub("", text)
    text = text.replace("\r", "").expandtabs(4)
    marker = "$ " if direction == "IN" else "  "
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} [{sid}] [{user}@{ip}] {marker}{text}\n"
    enqueue_log(line.encode("utf-8"))


def run_log_writer(log_path: str) -> int:
    os.umask(0o077)
    os.makedirs(os.path.dirname(log_path), mode=0o700, exist_ok=True)
    pending = b""
    for chunk in iter(lambda: sys.stdin.buffer.read1(65536), b""):
        batch, separator, pending = (pending + chunk).rpartition(b"\n")
        if not separator:
            continue
        batch += separator
        try:
            if os.path.getsize(log_path) + len(batch) > TERMINAL_LOG_MAX_BYTES:
                os.replace(log_path, log_path + ".1")
        except FileNotFoundError:
            pass
        with open(log_path, "ab") as handle:
            handle.write(batch)
    return 0


def log_stream(event: str, sid: str, data: bytes) -> None:
    if not DEBUG_STREAM:
        return
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        with open(STREAM_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "ts": int(time.time() * 1000),
                "event": event,
                "sid": sid,
                "len": len(data),
                "data_b64": base64.b64encode(data).decode("ascii"),
            }))
            handle.write("\n")
    except Exception:
        pass


def set_nonblocking(fd: int) -> None:
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)


class PtySession:
    def __init__(self, sid: str, home_dir: str, shell: str, cols: int, rows: int, enqueue_log, user: str, ip: str) -> None:
        self.sid = sid
        self.home_dir = home_dir
        self.shell = shell
        self.cols = cols
        self.rows = rows
        self.enqueue_log = enqueue_log
        self.user = user
        self.ip = ip
        self.input_log_buffer = bytearray()
        self.output_log_buffer = bytearray()
        self.last_input_command = ""
        self.master_fd = -1
        self.pid = -1
        self.closed = False
        self.lock = threading.Lock()
        self.buffer = bytearray()
        self.start_seq = 0
        self.max_buffer = 512 * 1024
        self.last_used = time.time()
        self._spawn()

    def _spawn(self) -> None:
        pid, master_fd = pty.fork()
        if pid == 0:
            env = os.environ.copy()
            env["TERM"] = env.get("TERM", "xterm-256color")
            env["HOME"] = self.home_dir
            env["SHELL"] = self.shell
            env["USER"] = env.get("USER", "sc-dsm-terminal")
            os.chdir(self.home_dir)
            os.execvpe(self.shell, [self.shell, "-i"], env)

        self.pid = pid
        self.master_fd = master_fd
        set_nonblocking(self.master_fd)
        self.resize(self.cols, self.rows)

    def resize(self, cols: int, rows: int) -> None:
        self.cols = max(20, cols)
        self.rows = max(8, rows)
        winsz = struct.pack("HHHH", self.rows, self.cols, 0, 0)
        fcntl.ioctl(self.master_fd, tty.TIOCSWINSZ, winsz)

    def append_output(self, data: bytes) -> None:
        log_stream("pty:read", self.sid, data)
        self.output_log_buffer.extend(data)
        while b"\n" in self.output_log_buffer:
            line, _, remainder = self.output_log_buffer.partition(b"\n")
            self.output_log_buffer = bytearray(remainder)
            if not self._is_command_echo(line):
                log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "OUT", line)
        if len(self.output_log_buffer) > 8192:
            log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "OUT", bytes(self.output_log_buffer))
            self.output_log_buffer.clear()
        with self.lock:
            self.buffer.extend(data)
            if len(self.buffer) > self.max_buffer:
                excess = len(self.buffer) - self.max_buffer
                del self.buffer[:excess]
                self.start_seq += excess
            self.last_used = time.time()

    def _is_command_echo(self, line: bytes) -> bool:
        command = self.last_input_command
        if not command:
            return False
        text = line.decode("utf-8", errors="replace").rstrip("\r")
        command_index = text.rfind(command)
        if command_index < 0:
            return False
        prefix = text[:command_index]
        if any(marker in prefix for marker in ("$", "#", ">", "%")):
            self.last_input_command = ""
            return True
        return False
    def read_from(self, cursor: int):
        with self.lock:
            if cursor < self.start_seq:
                cursor = self.start_seq
            offset = cursor - self.start_seq
            data = bytes(self.buffer[offset:])
            next_cursor = self.start_seq + len(self.buffer)
            self.last_used = time.time()
            return data, next_cursor

    def write(self, data: bytes) -> None:
        if self.closed:
            return
        log_stream("pty:write", self.sid, data)
        for byte in data:
            if byte in (10, 13):
                if self.input_log_buffer:
                    command = bytes(self.input_log_buffer)
                    self.last_input_command = command.decode("utf-8", errors="replace")
                    log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "IN", command)
                    self.input_log_buffer.clear()
            elif byte in (8, 127):
                if self.input_log_buffer:
                    self.input_log_buffer.pop()
            elif byte == 21:
                self.input_log_buffer.clear()
            elif byte >= 32 or byte == 9:
                self.input_log_buffer.append(byte)
        if len(self.input_log_buffer) > 8192:
            log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "IN", bytes(self.input_log_buffer))
            self.input_log_buffer.clear()
        os.write(self.master_fd, data)
        with self.lock:
            self.last_used = time.time()

    def terminate(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.input_log_buffer:
            log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "IN", bytes(self.input_log_buffer))
            self.input_log_buffer.clear()
        if self.output_log_buffer:
            log_terminal_event(self.enqueue_log, self.sid, self.user, self.ip, "OUT", bytes(self.output_log_buffer))
            self.output_log_buffer.clear()
        try:
            os.close(self.master_fd)
        except OSError:
            pass
        try:
            os.kill(self.pid, signal.SIGHUP)
        except OSError:
            pass


class PtyServer:
    def __init__(self, socket_path: str, home_dir: str, pidfile: str) -> None:
        self.socket_path = socket_path
        self.home_dir = home_dir
        self.log_path = os.path.join(os.path.dirname(home_dir), "logs", "terminal.log")
        self.log_writer = None
        self.log_socket = None
        self.log_queue = bytearray()
        self.dropped_logs = 0
        self.pidfile = pidfile
        self.shell = os.environ.get("SHELL", "/bin/sh")
        self.sessions = {}
        self.selector = selectors.DefaultSelector()
        self.server = None
        self.running = True
        self.session_counter = 0

    def start_log_writer(self) -> None:
        sender, receiver = socket.socketpair()
        try:
            with receiver:
                self.log_writer = subprocess.Popen(
                    [sys.executable, __file__, "--log-writer", self.log_path],
                    stdin=receiver,
                )
        except OSError as error:
            sender.close()
            print(f"PTY log writer unavailable: {error}", file=sys.stderr, flush=True)
            return
        sender.setblocking(False)
        self.log_socket = sender

    def enqueue_log(self, line: bytes) -> None:
        if self.log_socket is None:
            return
        if len(self.log_queue) + len(line) > TERMINAL_LOG_QUEUE_BYTES:
            self.dropped_logs += 1
            return
        if not self.log_queue:
            self.selector.register(self.log_socket, selectors.EVENT_WRITE, self.flush_logs)
        self.log_queue.extend(line)

    def flush_logs(self, log_socket) -> None:
        try:
            del self.log_queue[:log_socket.send(self.log_queue)]
        except BlockingIOError:
            return
        except OSError:
            self.log_queue.clear()
            self.selector.unregister(log_socket)
            log_socket.close()
            self.log_socket = None
            return
        if self.dropped_logs and len(self.log_queue) <= TERMINAL_LOG_QUEUE_BYTES // 2:
            self.log_queue.extend(f"[terminal logger skipped {self.dropped_logs} entries]\n".encode("ascii"))
            self.dropped_logs = 0
        if not self.log_queue:
            self.selector.unregister(log_socket)

    def next_sid(self) -> str:
        self.session_counter += 1
        return f"s{int(time.time())}-{os.getpid()}-{self.session_counter}"

    def serve(self) -> None:
        os.makedirs(os.path.dirname(self.socket_path), exist_ok=True)
        os.makedirs(self.home_dir, exist_ok=True)
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass

        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.socket_path)
        os.chmod(self.socket_path, 0o666)
        self.server.listen(16)
        self.server.setblocking(False)
        self.selector.register(self.server, selectors.EVENT_READ, self._accept)
        with open(self.pidfile, "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))

        print(f"PTY service ready on {self.socket_path}", file=sys.stderr, flush=True)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, self._handle_signal)
        signal.signal(signal.SIGINT, self._handle_signal)

        self.start_log_writer()
        try:
            while self.running:
                for key, _mask in self.selector.select(timeout=0.2):
                    key.data(key.fileobj)
                self._reap_sessions()
        finally:
            self._shutdown()

    def _handle_signal(self, _signum, _frame) -> None:
        self.running = False

    def _accept(self, sock) -> None:
        conn, _addr = sock.accept()
        conn.settimeout(2)
        try:
            raw = conn.recv(1024 * 1024)
            request = json.loads(raw.decode("utf-8"))
            response = self._handle_request(request)
        except Exception as exc:
            response = {"ok": False, "error": str(exc)}
        conn.sendall(json.dumps(response).encode("utf-8"))
        conn.close()

    def _handle_request(self, request):
        action = request.get("action")
        if action == "ping":
            return {"ok": True, "status": "ready"}

        if action == "create":
            cols = int(request.get("cols", 80))
            rows = int(request.get("rows", 24))
            sid = self.next_sid()
            session_home = os.path.join(self.home_dir, sid)
            os.makedirs(session_home, exist_ok=True)
            client = request.get("client") or {}
            session = PtySession(
                sid,
                session_home,
                self.shell,
                cols,
                rows,
                self.enqueue_log,
                str(client.get("user") or "unknown"),
                str(client.get("ip") or "unknown"),
            )
            self.sessions[sid] = session
            return {"ok": True, "sid": sid, "cursor": 0}

        sid = request.get("sid")
        session = self.sessions.get(sid)
        if not session:
            # A closed PTY is removed during the reap pass.  A browser can
            # still have one poll in flight at that point, so report a read
            # of a missing session as a normal closed session.  This is
            # especially common when more than one DSM window is open and
            # their polling/close requests interleave.
            if action == "read":
                return {
                    "ok": True,
                    "closed": True,
                    "cursor": int(request.get("cursor", 0)),
                    "data": "",
                }
            return {"ok": False, "error": "Session not found"}

        if action == "read":
            return self.output_response(session, int(request.get("cursor", 0)))

        if action == "write":
            cursor = int(request["cursor"]) if "cursor" in request else None
            data = base64.b64decode(request.get("data", ""))
            session.write(data)
            if cursor is not None and not session.closed:
                # A short wait catches ordinary PTY echo without blocking until command output.
                if select.select([session.master_fd], [], [], PTY_ECHO_WAIT_SECONDS)[0]:
                    self.read_pty_output(session, mark_eof=False)
                return self.output_response(session, cursor)
            return {"ok": True}

        if action == "resize":
            cols = int(request.get("cols", 80))
            rows = int(request.get("rows", 24))
            session.resize(cols, rows)
            return {"ok": True}

        if action == "close":
            session.terminate()
            self.sessions.pop(sid, None)
            return {"ok": True}

        return {"ok": False, "error": "Unsupported action"}

    def output_response(self, session, cursor):
        data, next_cursor = session.read_from(cursor)
        return {
            "ok": True,
            "closed": session.closed,
            "cursor": next_cursor,
            "data": base64.b64encode(data).decode("ascii"),
        }

    def read_pty_output(self, session, mark_eof=True) -> bool:
        try:
            data = os.read(session.master_fd, 8192)
        except BlockingIOError:
            return False
        except OSError as error:
            if error.errno not in (errno.EIO, errno.EBADF):
                raise
            data = b""
        if data:
            session.append_output(data)
            return True
        if mark_eof:
            session.closed = True
        return False

    def _reap_sessions(self) -> None:
        for sid in list(self.sessions):
            session = self.sessions[sid]
            if session.closed:
                self.sessions.pop(sid, None)
                continue
            if self.read_pty_output(session):
                continue
            try:
                pid, _status = os.waitpid(session.pid, os.WNOHANG)
                if pid == session.pid:
                    session.closed = True
            except ChildProcessError:
                session.closed = True

    def _shutdown(self) -> None:
        for session in list(self.sessions.values()):
            session.terminate()
        self.sessions.clear()
        if self.log_socket is not None:
            while self.log_queue and self.log_socket is not None:
                if not select.select([], [self.log_socket], [], 0.2)[1]:
                    break
                self.flush_logs(self.log_socket)
            if self.log_socket is not None:
                self.log_socket.close()
        if self.log_writer is not None:
            try:
                self.log_writer.wait(timeout=1)
            except subprocess.TimeoutExpired:
                self.log_writer.kill()
                self.log_writer.wait()
        if self.server:
            self.selector.unregister(self.server)
            self.server.close()
        try:
            os.unlink(self.socket_path)
        except FileNotFoundError:
            pass
        try:
            os.unlink(self.pidfile)
        except FileNotFoundError:
            pass


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--log-writer":
        return run_log_writer(sys.argv[2])

    parser = argparse.ArgumentParser()
    parser.add_argument("--socket", required=True)
    parser.add_argument("--home", required=True)
    parser.add_argument("--pidfile", required=True)
    args = parser.parse_args()

    print("PTY service starting", file=sys.stderr, flush=True)
    server = PtyServer(args.socket, args.home, args.pidfile)
    try:
        server.serve()
    except Exception:
        traceback.print_exc()
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
