// Mentions in an observe comment are written as `@Name` in the body; the
// people picked in the composer go to the server as `mentioned_user_ids`.

const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

const nameRe = (name) =>
  new RegExp(`(^|[\\s(])@${escapeRe(name)}(?![\\p{L}\\p{N}_])`, "u");

/**
 * Ids of the picked people whose `@Name` is still in the body (deleting the
 * name from the text drops the mention).
 */
export function mentionedIdsInBody(body, picked) {
  const text = String(body ?? "");
  const ids = [];
  (picked ?? []).forEach((m) => {
    if (!m?.id || !m?.name || ids.includes(m.id)) return;
    if (nameRe(m.name).test(text)) ids.push(m.id);
  });
  return ids;
}

/**
 * The body split into text and mention parts, for display:
 * `[{type: "text"|"mention", value}]`. Longer names win.
 */
export function splitMentions(body, users) {
  const text = String(body ?? "");
  const names = [
    ...new Set((users ?? []).map((u) => u?.name).filter(Boolean)),
  ].sort((a, b) => b.length - a.length);
  if (!names.length) return [{ type: "text", value: text }];
  const re = new RegExp(
    `(^|[\\s(])(@(?:${names.map(escapeRe).join("|")}))(?![\\p{L}\\p{N}_])`,
    "gu",
  );
  const parts = [];
  let last = 0;
  let m;
  while ((m = re.exec(text)) !== null) {
    const start = m.index + m[1].length;
    if (start > last) parts.push({ type: "text", value: text.slice(last, start) });
    parts.push({ type: "mention", value: m[2] });
    last = start + m[2].length;
  }
  if (last < text.length) parts.push({ type: "text", value: text.slice(last) });
  return parts;
}

export const displayName = (user) =>
  user?.name?.trim() || user?.email || "Unknown user";
