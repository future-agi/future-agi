/**
 * Launch visibility defaults for shared shortcuts and error-state controls.
 *
 * Mirrors the launch surface visibility rules so shared utilities (keymap,
 * ErrorState) hide unreleased shortcuts and unreadable cross-origin request IDs
 * even before the full launchSwitch module is mounted, and allows a downstream
 * launchSwitch provider to override them dynamically.
 */

const LAUNCH_KEYMAP_SURFACES = Object.freeze([
  "global",
  "list",
  "grid",
  "row",
  "review",
  "newExperiment",
]);

const HIDDEN_LAUNCH_SHORTCUTS = Object.freeze([
  "grid:history",
  "row:saveVersion",
  "row:splits",
  "row:tab",
  "leaderboard:*",
  "experiments:*",
  "results:*",
  "drawer:*",
  "matrix:*",
  "paths:*",
  "summary:*",
  "taskCompare:*",
]);

const HIDDEN_LAUNCH_SURFACES = new Set(["errors.requestId"]);

let customProvider = null;

export function setLaunchVisibilityProvider(provider) {
  customProvider = provider || null;
}

const matchesGlob = (pattern, value) => {
  if (pattern === value) return true;
  if (!pattern.includes("*")) return false;
  const escaped = pattern
    .replace(/[.+?^${}()|[\]\\]/g, "\\$&")
    .replace(/\*/g, ".*");
  return new RegExp(`^${escaped}$`).test(value);
};

export function isLaunchBuild() {
  if (customProvider?.isLaunchBuild) {
    return Boolean(customProvider.isLaunchBuild());
  }
  const env = typeof import.meta !== "undefined" ? import.meta.env : undefined;
  return String(env?.VITE_SHOW_UNRELEASED_PARTS || "").toLowerCase() !== "true";
}

export function isSurfaceShown(surfaceId) {
  if (customProvider?.isSurfaceShown) {
    return Boolean(customProvider.isSurfaceShown(surfaceId));
  }
  if (!isLaunchBuild()) return true;
  return !HIDDEN_LAUNCH_SURFACES.has(surfaceId);
}

export function isShortcutShown(surface, action) {
  if (customProvider?.isShortcutShown) {
    return Boolean(customProvider.isShortcutShown(surface, action));
  }
  if (!isLaunchBuild()) return true;
  if (surface && !LAUNCH_KEYMAP_SURFACES.includes(surface)) return false;
  const key = `${surface}:${action}`;
  return !HIDDEN_LAUNCH_SHORTCUTS.some((glob) => matchesGlob(glob, key));
}
