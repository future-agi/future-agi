import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { fetchTopicsConfig } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { prefetchLiveRead } from "./liveApi";
import {
  mapReadParams,
  openingWindow,
  periodChoices,
  reportWindow,
} from "./liveModel";

const DAY_MS = 86400000;
const loadMap = () => import("./LiveMap");
const QUIET = { upgradeRefusalHandled: true };

/**
 * The full map's code and its read (E33), started as soon as the hub opens
 * on a project's Topics with the map (`?view=map`), rather than once the
 * project's details, the flags, the Topics settings and the page's code
 * have loaded. Only with no filters and once settings confirm Topics is live,
 * on the key the map reads (its window, period and grouping as the page picks
 * them), so the map finds the read under way. `landing` false starts nothing.
 */
export function useEarlyMapRead(projectId, landing, params) {
  const client = useContext(QueryClientContext);
  const map = Boolean(landing && projectId && params?.get("view") === "map");
  const plain =
    map &&
    !["cohort", "filters", "start", "end"].some((name) => params.has(name));
  const lens = params?.get("map") === "did" ? "did" : params?.get("lens");
  const days = params?.get("days") || null;
  useEffect(() => {
    if (!plain || !client) return undefined;
    let gone = false;
    loadMap().catch(() => {});
    client
      .fetchQuery({
        queryKey: topicsKeys.config(projectId),
        queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal, QUIET),
        meta: { errorHandled: true },
      })
      .then((config) => {
        if (gone || config?.status !== "live") return;
        const { chosen } = periodChoices(days, true);
        const date = reportWindow(chosen.id, openingWindow(projectId));
        const span = (Date.parse(date.end) - Date.parse(date.start)) / DAY_MS;
        prefetchLiveRead(
          client,
          "map",
          mapReadParams({
            projectId,
            lens: lens || "want",
            end: date.end,
            days: String(span),
            filters: [],
          }),
        );
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [client, projectId, plain, lens, days]);
}
