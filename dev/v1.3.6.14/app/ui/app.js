const mount = document.getElementById("terminalMount");
const statusNode = document.getElementById("status");
const topbarNode = document.getElementById("topbar");

let sessionId = "";
let cursor = 0;
let pollTimer = null;
let terminal = null;
let pendingWrites = [];
let processingWriteQueue = false;
let pollInFlight = false;
let pollRequestedWhileBusy = false;
let lastQueuedInput = "";
let lastQueuedInputAt = 0;
const INIT_RETRY_DELAY_MS = 350;
const INIT_TIMEOUT_MS = 15000;
const DUPLICATE_INPUT_WINDOW_MS = 20;
const PTY_CLOSE_DELAY_MS = 700;
const DEBUG_FRONTEND = false;
const FONT_STORAGE_KEY = "dsm-terminal-font-family";
const DEFAULT_FONT_FAMILY = "Menlo, Monaco, Consolas, monospace";

function getSavedFontFamily() {
  try {
    return window.localStorage.getItem(FONT_STORAGE_KEY) || DEFAULT_FONT_FAMILY;
  } catch (error) {
    return DEFAULT_FONT_FAMILY;
  }
}

function applyFontFamily(fontFamily) {
  if (!terminal || !fontFamily) {
    return;
  }
  terminal.options.fontFamily = fontFamily;
  terminal.refresh(0, Math.max(0, terminal.rows - 1));
  syncTerminalSize();
  void sendResize();
}

function applyTerminalAppearance() {
  const appearance = readTerminalAppearance();
  const theme = getTerminalTheme(appearance);
  document.documentElement.dataset.terminalTheme = appearance.theme;
  document.documentElement.style.setProperty("--bg", theme.background);
  return theme;
}

function activateParentWindow() {
  try {
    const frame = window.frameElement;
    const winId = frame && frame.getAttribute("data-window-id");
    if (!winId || !window.parent || !window.parent.Ext) {
      return;
    }

    const cmp = window.parent.Ext.getCmp(winId);
    if (!cmp) {
      return;
    }

    cmp.toFront();
    if (typeof cmp.setActive === "function") {
      cmp.setActive();
    }
  } catch (error) {
  }
}

function notifyParentPtyClosed() {
  try {
    const frame = window.frameElement;
    const windowId = frame && frame.getAttribute("data-window-id");
    if (!windowId || !window.parent || !window.parent.postMessage) {
      return;
    }

    window.parent.postMessage({
      type: "dsm-terminal-pty-closed",
      windowId
    }, "*");
  } catch (error) {
  }
}

function focusTerminal() {
  if (!terminal) {
    return;
  }

  terminal.focus();
  scrollTerminalToBottom();
}

function setStatus(message, isError = false) {
  statusNode.textContent = message || "";
  statusNode.classList.toggle("error", isError);
  if (topbarNode) {
    topbarNode.classList.toggle("hidden", !message);
  }
}

function base64Encode(value) {
  return window.btoa(unescape(encodeURIComponent(value)));
}

function renderOutput(payload) {
  if (!payload.data || payload.cursor <= cursor) {
    return false;
  }

  const bytes = window.atob(payload.data);
  const unseen = bytes.slice(Math.max(0, bytes.length - (payload.cursor - cursor)));
  terminal.write(Uint8Array.from(unseen, (byte) => byte.charCodeAt(0)), scrollTerminalToBottom);
  cursor = payload.cursor;
  return true;
}

function terminalCols() {
  const cellWidth = terminal && terminal._core && terminal._core._renderService &&
    terminal._core._renderService.dimensions &&
    terminal._core._renderService.dimensions.css &&
    terminal._core._renderService.dimensions.css.cell &&
    terminal._core._renderService.dimensions.css.cell.width;
  return Math.max(40, Math.floor(mount.clientWidth / (cellWidth || 9)));
}

function terminalRows() {
  const cellHeight = terminal && terminal._core && terminal._core._renderService &&
    terminal._core._renderService.dimensions &&
    terminal._core._renderService.dimensions.css &&
    terminal._core._renderService.dimensions.css.cell &&
    terminal._core._renderService.dimensions.css.cell.height;
  return Math.max(10, Math.floor(mount.clientHeight / (cellHeight || 18)));
}

function scrollTerminalToBottom() {
  if (!terminal) {
    return;
  }

  window.setTimeout(() => {
    if (terminal) {
      terminal.scrollToBottom();
    }
  }, 0);
}

function syncTerminalSize() {
  if (!terminal) {
    return;
  }

  const cols = terminalCols();
  const rows = terminalRows();
  if (cols !== terminal.cols || rows !== terminal.rows) {
    terminal.resize(cols, rows);
  }
}

function debugLog(event, data) {
  if (!DEBUG_FRONTEND) {
    return;
  }

  const payload = JSON.stringify({
    event,
    data
  });

  try {
    if (navigator.sendBeacon) {
      navigator.sendBeacon("debug.cgi", new Blob([payload], { type: "application/json" }));
      return;
    }
  } catch (error) {
  }

  try {
    void fetch("debug.cgi", {
      method: "POST",
      headers: {
        "Content-Type": "application/json"
      },
      body: payload
    });
  } catch (error) {
  }
}

function getDsmToken() {
  try {
    const desktop = window.parent;
    if (typeof desktop._S === "function") {
      const token = desktop._S("SynoToken");
      return typeof token === "string" ? token : "";
    }
  } catch (error) {
    // The DSM desktop session is only accessible from a same-origin frame.
  }
  return "";
}

async function callApi(payload, { keepalive = false } = {}) {
  const headers = { "Content-Type": "application/json" };
  const token = getDsmToken();
  if (token) {
    headers["X-SYNO-TOKEN"] = token;
  }

  const response = await fetch("pty.cgi", {
    method: "POST",
    mode: "same-origin",
    headers,
    keepalive,
    body: JSON.stringify(payload)
  });

  if (response.status === 401) {
    const payload = await response.json().catch(() => null);
    const auth = payload && payload.auth;
    const sent = token ? "yes" : "no";
    if (auth && typeof auth.reason === "string") {
      const cookie = auth.cookieReceived ? "yes" : "no";
      const received = auth.tokenReceived ? "yes" : "no";
      throw new Error(`HTTP 401 (${auth.reason}, cookie received: ${cookie}, token sent: ${sent}, token received: ${received})`);
    }
    throw new Error(`HTTP 401 (no CGI diagnostic, token sent: ${sent})`);
  }

  if (!response.ok) {
    throw new Error(`HTTP ${response.status}`);
  }

  return response.json();
}

function queueInput(data) {
  if (!data) {
    return;
  }

  const now = Date.now();
  if (data === lastQueuedInput && (now - lastQueuedInputAt) < DUPLICATE_INPUT_WINDOW_MS) {
    debugLog("queueInput:deduped", {
      data
    });
    return;
  }

  lastQueuedInput = data;
  lastQueuedInputAt = now;
  debugLog("queueInput", {
    data
  });

  pendingWrites.push(data);
  void processWriteQueue();
}

async function processWriteQueue() {
  if (!sessionId || !terminal || processingWriteQueue || pendingWrites.length === 0) {
    return;
  }

  processingWriteQueue = true;

  while (sessionId && terminal && pendingWrites.length > 0) {
    const data = pendingWrites.shift();
    debugLog("flushInput:start", {
      data
    });

    try {
      const payload = await callApi({
        action: "write",
        sid: sessionId,
        cursor,
        data: base64Encode(data)
      });
      if (!payload.ok) {
        throw new Error(payload.error || "Write failed");
      }
      debugLog("flushInput:ok", {
        data
      });
      const rendered = renderOutput(payload);
      if (payload.closed) {
        handleClosedSession();
        break;
      }
      schedulePoll(!rendered);
    } catch (error) {
      debugLog("flushInput:error", {
        data,
        error: error.message
      });
      pendingWrites.unshift(data);
      terminal.write(`\r\nERROR: ${error.message}\r\n`);
      setStatus(`PTY write failed: ${error.message}`, true);
      break;
    }
  }

  processingWriteQueue = false;
}

function schedulePoll(immediate = false) {
  if (pollInFlight) {
    pollRequestedWhileBusy = pollRequestedWhileBusy || immediate;
    return;
  }
  if (pollTimer) {
    window.clearTimeout(pollTimer);
  }
  pollTimer = window.setTimeout(pollOutput, immediate ? 0 : 50);
}

function handleClosedSession() {
  setStatus("PTY session closed. Closing window...", true);
  sessionId = "";
  pendingWrites = [];
  pollInFlight = false;
  window.setTimeout(notifyParentPtyClosed, PTY_CLOSE_DELAY_MS);
}

async function pollOutput() {
  if (!sessionId || !terminal || pollInFlight) {
    return;
  }

  if (pollTimer) {
    window.clearTimeout(pollTimer);
    pollTimer = null;
  }

  pollInFlight = true;

  try {
    const payload = await callApi({
      action: "read",
      sid: sessionId,
      cursor
    });

    if (!payload.ok) {
      throw new Error(payload.error || "Read failed");
    }

    renderOutput(payload);

    if (payload.closed) {
      handleClosedSession();
      return;
    }

    setStatus("");
  } catch (error) {
    // The backend may reap a closed PTY before this window's final poll
    // arrives. Treat that as a normal session close instead of surfacing a
    // misleading read failure. This also keeps independent terminal windows
    // from looking like they failed when one session has ended.
    if (error && error.message === "Session not found") {
      handleClosedSession();
      return;
    }
    setStatus(`PTY read failed: ${error.message}`, true);
    pollInFlight = false;
    return;
  }

  pollInFlight = false;
  if (pollRequestedWhileBusy) {
    pollRequestedWhileBusy = false;
    schedulePoll(true);
    return;
  }
  schedulePoll();
}

async function sendResize() {
  if (!sessionId || !terminal) {
    return;
  }
  try {
    syncTerminalSize();
    const cols = terminal.cols;
    const rows = terminal.rows;
    scrollTerminalToBottom();
    await callApi({
      action: "resize",
      sid: sessionId,
      cols,
      rows
    });
  } catch (error) {
  }
}

async function initSession() {
  const deadline = Date.now() + INIT_TIMEOUT_MS;
  setStatus("PTY service starting...");

  while (Date.now() < deadline) {
    try {
      const payload = await callApi({
        action: "create",
        cols: terminalCols(),
        rows: terminalRows()
      });
      if (!payload.ok) {
        throw new Error(payload.error || "Unable to initialize PTY session");
      }

      sessionId = payload.sid;
      cursor = payload.cursor || 0;
      setStatus("");
      await sendResize();
      terminal.focus();
      schedulePoll(true);
      return;
    } catch (error) {
      const message = error && error.message ? error.message : "Unable to initialize PTY session";
      if (message.startsWith("HTTP 401")) {
        statusNode.dataset.authDiagnostic = message;
      }
      if (message === "PTY service is not running" || message === "Failed to reach PTY service") {
        setStatus("PTY service starting...");
        await new Promise((resolve) => window.setTimeout(resolve, INIT_RETRY_DELAY_MS));
        continue;
      }

      setStatus(`Failed to initialize PTY session: ${message}`, true);
      return;
    }
  }

  setStatus("Failed to initialize PTY session: timed out waiting for PTY service", true);
}

function initTerminal() {
  terminal = new Terminal({
    cols: terminalCols(),
    rows: terminalRows(),
    cursorBlink: true,
    fontFamily: getSavedFontFamily(),
    fontSize: 13,
    lineHeight: 1.45,
    theme: applyTerminalAppearance(),
    allowTransparency: false,
    convertEol: false,
    scrollback: 5000,
    disableStdin: false,
    cancelEvents: true
  });

  terminal.open(mount);
  terminal.focus();
  syncTerminalSize();
  terminal.attachCustomKeyEventHandler((event) => {
    activateParentWindow();
    debugLog("customKeyEvent", {
      type: event.type,
      key: event.key,
      code: event.code,
      repeat: !!event.repeat,
      ctrl: !!event.ctrlKey,
      alt: !!event.altKey,
      shift: !!event.shiftKey,
      meta: !!event.metaKey
    });
    return true;
  });
  terminal.onData((data) => {
    debugLog("terminal:onData", {
      data
    });
    if (sessionId) {
      queueInput(data);
    }
  });
  terminal.onWriteParsed(() => {
    debugLog("terminal:writeParsed", {
      baseY: terminal.buffer.active.baseY,
      viewportY: terminal.buffer.active.viewportY,
      cols: terminal.cols,
      rows: terminal.rows
    });
    scrollTerminalToBottom();
  });
  terminal.onLineFeed(() => {
    debugLog("terminal:lineFeed", {
      baseY: terminal.buffer.active.baseY,
      viewportY: terminal.buffer.active.viewportY
    });
    scrollTerminalToBottom();
  });

  if (window.ResizeObserver) {
    const observer = new window.ResizeObserver(() => {
      void sendResize();
    });
    observer.observe(mount);
  }
}

document.addEventListener("mousedown", activateParentWindow);
document.addEventListener("focusin", activateParentWindow);
window.addEventListener("resize", sendResize);
window.addEventListener("message", (event) => {
  const data = event && event.data;
  if (!data) {
    return;
  }
  if (data.type === "dsm-terminal-font-change") {
    applyFontFamily(data.fontFamily);
    return;
  }
  if (data.type !== "dsm-terminal-focus") {
    return;
  }
  focusTerminal();
});
window.addEventListener("storage", (event) => {
  if ((event.key === TERMINAL_APPEARANCE_KEY || event.key === null) && terminal) {
    terminal.options.theme = applyTerminalAppearance();
  }
  if (event.key === FONT_STORAGE_KEY && event.newValue) {
    applyFontFamily(event.newValue);
  }
});
window.addEventListener("beforeunload", () => {
  if (!sessionId) {
    return;
  }
  void callApi({
    action: "close",
    sid: sessionId
  }, { keepalive: true }).catch(() => {});
});

initTerminal();
void initSession();
