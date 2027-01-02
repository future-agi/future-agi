import { OMEGA_STATE } from "src/sections/omega/shared";

/**
 * The server says this deployment does not exist (any more). A 404 of
 * something in between does not carry its code and proves nothing.
 */
export const isDeploymentGone = (error) =>
  error?.state === OMEGA_STATE.NOT_FOUND && error.code === "not_found";

/** Failed empty reads show an error; populated cached lists stay usable. */
export function errorWithoutData(query) {
  return (
    Boolean(query.error) &&
    (query.data == null ||
      (Array.isArray(query.data) && query.data.length === 0))
  );
}
