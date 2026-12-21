import { useOrgOverview } from "src/sections/topics/explore/live/customize/customizeApi";
import { orgPage } from "./orgOverviewModel";

/**
 * All projects' read (E21) under its filters: the full read, and under
 * filters the counts read beside it, so each project's numbers paint as
 * soon as they are in and its topics after (`orgPage`). A full read
 * already in (filters applied again) needs no counts read.
 * Answers `{org, page}`: the full read's query, and what the page shows.
 */
export function useOrgPage(range, enabled, filters) {
  const filtered = filters.length > 0;
  const org = useOrgOverview(range, enabled, undefined, filters);
  const fullIn = Boolean(org.data) && !org.isPlaceholderData;
  const counts = useOrgOverview(
    range,
    Boolean(enabled) && filtered && !fullIn,
    undefined,
    filters,
    "counts",
  );
  return { org, page: orgPage(filtered, org, counts) };
}
