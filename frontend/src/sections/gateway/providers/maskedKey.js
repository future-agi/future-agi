// A saved provider key, shown as the last four characters only: "••••a1b2".
// `hint` is the key_hint the gateway config read carries for an Owner or Admin
// (its fragment looks like "sk-proj-…a1b2": an optional vendor prefix, "…",
// then the key's last four characters exactly). Only the text after "…" is
// shown, so no prefix character ever is. Returns null when there is no
// fragment to show.
const SEPARATOR = "…";

export function maskedKey(hint) {
  const fragment = hint?.fragment;
  if (typeof fragment !== "string") return null;
  const at = fragment.lastIndexOf(SEPARATOR);
  const tail = (
    at >= 0 ? fragment.slice(at + SEPARATOR.length) : fragment
  ).slice(-4);
  return tail ? `••••${tail}` : null;
}
