// Who takes Cmd/Ctrl+K. Plain Cmd/Ctrl+K opens Falcon AI where the
// deployment allows it and its launcher (the floating button's listener) is
// mounted, and the app's command palette everywhere else; while the palette
// is open, it closes the palette. Cmd/Ctrl+Shift+K and the palette action
// always belong to the palette. Both listeners ask commandKOwner with the
// same answers at the moment of the key press, so the result never depends on
// which of them registered first.
//
// Each mounted palette registers itself as a host; the first one mounted is
// the active one, so two hosts can never show two palettes.
const hosts = [];
// Mounted Falcon AI launchers that listen for Cmd/Ctrl+K. A page without one
// (the Console has its own palette outside the dashboard layout) keeps the
// key for the palette.
const falconLaunchers = [];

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

/** Whether an app palette is mounted to answer the palette shortcuts. */
export function appPaletteOwnsCommandShortcut() {
  return hosts.length > 0;
}

// The earlier name of the palette's answer.
export const dsxOwnsCommandShortcut = appPaletteOwnsCommandShortcut;

/** Register a mounted Falcon AI launcher; returns the function that removes it. */
export const registerFalconLauncher = (id) => register(falconLaunchers, id);

/**
 * Which surface answers plain Cmd/Ctrl+K: "palette" while the palette is open
 * (the key closes it), "falcon" where the deployment allows Falcon AI and a
 * Falcon launcher is mounted, and "palette" otherwise.
 */
export function commandKOwner({ falconAllowed, paletteOpen }) {
  if (paletteOpen) return "palette";
  return falconAllowed && falconLaunchers.length > 0 ? "falcon" : "palette";
}
