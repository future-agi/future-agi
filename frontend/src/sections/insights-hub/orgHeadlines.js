import { useOrgOverview } from "src/sections/topics/explore/live/customize/customizeApi";
import { readShare } from "./orgOverviewModel";

// Each project's headline measure for its card on the "Pick a project"
// page: the resolution rate Topics measured over the past week, from the All
// projects read (E21). One request answers every card, and the server keeps
// the answer for five minutes. It needs the topicsTab flag: with it off, or
// while the read loads or fails, the cards show no measure.

const HOUR_MS = 60 * 60 * 1000;
const WEEK_MS = 7 * 24 * HOUR_MS;

/**
 * The past week the read covers, to the hour: the server keeps an answer
 * for five minutes under its exact window, so a window that moves with
 * every request would never be read from its cache.
 */
export function headlineWindow(now = Date.now()) {
  const end = Math.ceil(now / HOUR_MS) * HOUR_MS;
  return {
    start: new Date(end - WEEK_MS).toISOString(),
    end: new Date(end).toISOString(),
  };
}

/** "71%" for 0.71; null when there is no rate. */
export function headlineText(value) {
  return Number.isFinite(value) ? `${Math.round(value * 100)}%` : null;
}

const capitalised = (word) =>
  word ? `${word[0].toUpperCase()}${word.slice(1)}` : word;

/**
 * Project id -> {label, text, total} from the E21 result, for each project
 * whose Topics measured a rate. `total` is what Topics counted over the same
 * week in the project's own unit ({count, label}: "Sessions · 7 days", runs
 * on an agent, calls on a voice project), as its Topics tab and All projects
 * say it, with `read` ("70% of sessions read") where it reads a share of
 * them; null while its Topics is not live.
 */
export function headlinesFrom(result) {
  const byProject = new Map();
  (result?.projects || []).forEach((row) => {
    const text = headlineText(row?.measure?.value);
    if (!row?.project_id || !text) return;
    const many = row.unit_label?.many || "sessions";
    const read = readShare(row);
    const total =
      row.topics_live && Number.isFinite(row.sessions)
        ? {
            count: row.sessions,
            label: `${capitalised(many)} · 7 days`,
            ...(read && { read }),
          }
        : null;
    // The read's window is the past week.
    byProject.set(String(row.project_id), {
      label: `${row.measure.label || "Resolution rate"} · 7 days`,
      text,
      total,
    });
  });
  return byProject;
}

// The All projects read itself, under its own key: the overview and the
// cards share one request, never two of the same URL at once.
export function useOrgHeadlines(enabled) {
  return useOrgOverview(headlineWindow(), enabled, headlinesFrom);
}
