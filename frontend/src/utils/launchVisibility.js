/**
 * Launch visibility defaults for shared shortcuts and error-state controls.
 *
 * Mirrors the launch surface visibility rules so shared utilities (keymap,
 * ErrorState) hide unreleased shortcuts and controls even before the full
 * launchSwitch module is mounted, and allows a downstream launchSwitch
 * provider to override them dynamically.
 */
import { LAUNCH_KEYMAP_SURFACES } from "src/launch/launchSurfaces";

const SHOWN_KEYMAP_SURFACES = Object.freeze([
  ...LAUNCH_KEYMAP_SURFACES,
  "newExperiment",
]);

// Keys the keymap reserves but no screen handles: they stay off, so the `?`
// sheet lists only keys that work. Bind the key before taking it off here.
const HIDDEN_LAUNCH_SHORTCUTS = Object.freeze([
  "results:nextRegressed",
  "results:prevRegressed",
  "results:trajectoryTab",
  "results:openSideBySide",
  "results:peek",
  "results:filter",
  "results:columns",
  "results:copyOutput",
  "results:rerunWithChanges",
  "drawer:nextRegressed",
  "drawer:prevRegressed",
  "drawer:submit",
  "drawer:pick*",
  "drawer:peek",
  "drawer:copyOutput",
  "drawer:rerunWithChanges",
  "taskCompare:timelineView",
  "taskCompare:rerunWithChanges",
  // `I` opens Test a fix on the Paths page (IterateDock).
  "paths:inspectNode",
]);

// None today: the API exposes X-Request-ID, so errors.requestId shows.
const HIDDEN_LAUNCH_SURFACES = new Set();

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
  if (surface && !SHOWN_KEYMAP_SURFACES.includes(surface)) return false;
  const key = `${surface}:${action}`;
  return !HIDDEN_LAUNCH_SHORTCUTS.some((glob) => matchesGlob(glob, key));
}
