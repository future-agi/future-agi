import { useQuery } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { topicsKeys } from "src/sections/topics/explore/api/topicsKeys";

// Each project's headline measure for its card on the "Pick a project"
// page: the resolution rate Topics measured over the past week, from the All
// projects read (E21). One request answers every card, and the server keeps
// the answer for five minutes. It needs the topicsTab flag: with it off, or
// while the read loads or fails, the cards show no measure.

/** "71%" for 0.71; null when there is no rate. */
export function headlineText(value) {
  return Number.isFinite(value) ? `${Math.round(value * 100)}%` : null;
}

/**
 * Project id -> {label, text} from the E21 result, for each project whose
 * Topics measured a rate.
 */
export function headlinesFrom(result) {
  const byProject = new Map();
  (result?.projects || []).forEach((row) => {
    const text = headlineText(row?.measure?.value);
    if (!row?.project_id || !text) return;
    // The read's window is the past week, beside the card's 30-day count.
    byProject.set(String(row.project_id), {
      label: `${row.measure.label || "Resolution rate"} · 7 days`,
      text,
    });
  });
  return byProject;
}

export function useOrgHeadlines(enabled) {
  return useQuery({
    queryKey: topicsKeys.org({ view: "headlines" }),
    queryFn: async ({ signal }) => {
      const response = await axios.get(
        apiPath("/tracer/topics/org-overview/"),
        { signal },
      );
      return headlinesFrom(response?.data?.result);
    },
    enabled: Boolean(enabled),
    staleTime: 5 * 60_000,
    retry: false,
    meta: { errorHandled: true },
  });
}
