const TERMINAL_APPEARANCE_KEY = "dsm-terminal-appearance";
const TERMINAL_THEMES = {
  light: {
    background: "#f3f5f9",
    foreground: "#1f1f1f",
    cursor: "#0f6fdb",
    selectionBackground: "rgba(15, 111, 219, 0.18)"
  },
  dark: {
    background: "#171b22",
    foreground: "#e6edf3",
    cursor: "#79b8ff",
    cursorAccent: "#171b22",
    selectionBackground: "rgba(121, 184, 255, 0.30)"
  }
};

function readTerminalAppearance() {
  let saved;
  try {
    saved = JSON.parse(window.localStorage.getItem(TERMINAL_APPEARANCE_KEY));
  } catch (error) {
    // Use defaults when storage is unavailable or the stored value is invalid.
  }

  const colours = (saved && saved.colours) || {};
  const validColour = (colour) => typeof colour === "string" && /^#[0-9a-f]{6}$/i.test(colour);
  return {
    theme: saved && saved.theme === "dark" ? "dark" : "light",
    colours: {
      light: validColour(colours.light) ? colours.light : "",
      dark: validColour(colours.dark) ? colours.dark : ""
    }
  };
}

function getTerminalTheme(appearance) {
  const defaults = TERMINAL_THEMES[appearance.theme];
  return {
    ...defaults,
    foreground: appearance.colours[appearance.theme] || defaults.foreground
  };
}
