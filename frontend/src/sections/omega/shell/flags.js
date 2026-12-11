/**
 * Feature flag helper for Omega Console route/navigation gating.
 *
 * Ensures VITE_OMEGA_CONSOLE route registration and sidebar navigation stay in
 * strict lockstep: disabled by default when unset, enabled only when set to an
 * explicit truthy flag ("1" / "true").
 */
export function isOmegaConsoleEnabled(env = import.meta.env) {
  const raw = String(env?.VITE_OMEGA_CONSOLE ?? "")
    .trim()
    .toLowerCase();
  return raw === "1" || raw === "true";
}
