// Setting Topics up: what the setup preview found and what the project
// reads in a week, from the preview the server keeps (E04).

const isOther = (name) => /^other$/i.test(String(name ?? "").trim());

// The preview is optional: past this long reading, Next: turn on goes on
// without it.
export const PREVIEW_PATIENCE_MS = 30000;

/**
 * The sample's What users want topics as the outcome bars draw them,
 * biggest first, with Other last.
 */
export function setupFound(preview) {
  const want = (preview?.topics ?? []).filter(
    (t) => !t.lens || t.lens === "want",
  );
  const rows = want.map((t) => ({
    id: t.name,
    name: t.name,
    sessions: t.sessions ?? 0,
    outcomes: t.outcomes ?? null,
  }));
  const named = rows
    .filter((t) => !isOther(t.name))
    .sort((a, b) => b.sessions - a.sessions);
  return [...named, ...rows.filter((t) => isOther(t.name))];
}

/** "1 topic", "3 topics": the preview's count of what it found. */
export const topicCount = (n) => `${n} ${n === 1 ? "topic" : "topics"}`;

/** The last 7 days of units per day, and their total (null unread). */
export function setupWeek(preview) {
  const days = (preview?.daily ?? []).slice(-7).map((d) => d.sessions ?? 0);
  if (!days.length) return { daily: [], total: null };
  return { daily: days, total: days.reduce((sum, n) => sum + n, 0) };
}
