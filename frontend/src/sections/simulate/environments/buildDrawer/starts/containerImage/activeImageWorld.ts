import { ACTIVE_IMAGE_WORLD_STORAGE_KEY } from "src/api/simulate-environments/containerImageWorlds";

// The inspection a reopened form continues from. Storage can be off or full;
// the form then only starts blank.

export function readActiveWorldId(): string | null {
  try {
    return window.sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function writeActiveWorldId(id?: string) {
  try {
    if (id) {
      window.sessionStorage.setItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY, String(id));
    }
  } catch {
    // Not kept: see above.
  }
}

export function clearActiveWorldId() {
  try {
    window.sessionStorage.removeItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY);
  } catch {
    // Nothing kept to clear.
  }
}
