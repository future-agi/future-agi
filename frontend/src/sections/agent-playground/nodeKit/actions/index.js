// Widget actions named by `ui:actions` (e.g. "ai-generate-code"). An action is
// frontend code with a fixed endpoint; the backend only names it. Unknown
// names are not shown.
const registered = new Map();

/**
 * Register an action component. It receives
 * { value, onChange, schema, path, nodeId, disabled, getValues }.
 */
export function registerAction(name, component) {
  if (typeof name === "string" && name && component)
    registered.set(name, component);
}

export function unregisterAction(name) {
  registered.delete(name);
}

/** The known actions among `names`, as [{ name, Component }]. */
export const resolveActions = (names) =>
  (Array.isArray(names) ? names : [])
    .filter((name) => registered.has(name))
    .map((name) => ({ name, Component: registered.get(name) }));
