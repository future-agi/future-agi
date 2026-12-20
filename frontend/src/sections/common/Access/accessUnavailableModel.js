/**
 * Resolve the effective fail-closed permission state from `#8841`'s
 * `useDatasetAccess` hook return shape (`{ status, unavailable, can, isLoading, view }`).
 * Never grants access when permissions are unavailable or unconfigured.
 */
export function resolveAccessPermissionState(access, permission = "view") {
  if (!access || access.isLoading || access.status === "loading") {
    return "loading";
  }
  if (
    access.unavailable ||
    access.status === "unavailable" ||
    !access.view?.me?.perms
  ) {
    return "unavailable";
  }
  return access.can?.[permission] ? "granted" : "denied";
}
