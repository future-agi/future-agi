// Who takes Cmd/Ctrl+K: the app's command palette, on every page. The Falcon
// AI assistant takes no key. Each mounted palette registers itself as a host;
// the first one mounted is the active one, so two hosts can never show two
// palettes.
const hosts = [];

const register = (list, id) => {
  list.push(id);
  return () => {
    const at = list.indexOf(id);
    if (at !== -1) list.splice(at, 1);
  };
};

/** Register a mounted palette; returns the function that removes it. */
export const registerPaletteHost = (id) => register(hosts, id);

/** The host that renders the palette, or null. */
export const activePaletteHost = () => hosts[0] ?? null;

/** Whether the app palette takes Cmd/Ctrl+K (a palette is mounted). */
export function appPaletteOwnsCommandShortcut() {
  return hosts.length > 0;
}

// The earlier name of the palette's answer.
export const dsxOwnsCommandShortcut = appPaletteOwnsCommandShortcut;

const falconCommandKOwners = [];

/** Register a mounted Falcon AI Cmd/Ctrl+K owner; returns the cleanup function. */
export const registerFalconCommandKOwner = (id) =>
  register(falconCommandKOwners, id);

/** Which surface currently owns plain Cmd/Ctrl+K on this page ("falcon" or "palette"). */
export function commandKOwner() {
  if (falconCommandKOwners.length > 0) return "falcon";
  return "palette";
}

/** True when the key was pressed inside a Monaco code editor. */
export const isCodeEditorTarget = (target) =>
  Boolean(target?.closest?.(".monaco-editor"));

/** True when focus is inside a text input, textarea, contenteditable, or Monaco editor. */
export function isEditableShortcutTarget(target) {
  const el =
    target && target.nodeType === 1
      ? target
      : typeof document !== "undefined"
        ? document.activeElement
        : null;
  if (!el || el.nodeType !== 1) return false;
  const tag = (el.tagName || "").toUpperCase();
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return true;
  if (el.isContentEditable) return true;
  if (typeof el.getAttribute === "function") {
    const ce = el.getAttribute("contenteditable");
    if (ce === "" || ce === "true" || ce === "plaintext-only") return true;
  }
  if (typeof el.closest === "function") {
    if (el.closest('[contenteditable="true"], [contenteditable=""], .monaco-editor')) {
      return true;
    }
  }
  return false;
}
