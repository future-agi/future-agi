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
