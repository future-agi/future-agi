import { SS_KEY_USER_ID } from "src/utils/sessionKeys";

/** Who is signed in. What a page keeps in its memory belongs to one person. */
export function personId() {
  try {
    return sessionStorage.getItem(SS_KEY_USER_ID) ?? "none";
  } catch {
    return "none";
  }
}
