import { useContext, useEffect } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import { useWhyExplainerFlag } from "src/sections/topics/why/whyExplainerFlag";
import { fetchTopicsConfig } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { defaultMeasureId } from "../measures";
import { prefetchLiveRead } from "./liveApi";
import {
  DEFAULT_PERIOD,
  liveLenses,
  openingWindow,
  reportWindow,
  scopeParams,
} from "./liveModel";

const loadDashboard = () => import("./LiveDashboard");
const QUIET = { upgradeRefusalHandled: true };

// The address's own choices that change what the landing reads. With any
// of them the page reads for itself; the landing is the common case.
const OWN_CHOICES = [
  "cohort",
  "filters",
  "sort",
  "measure",
  "compare",
  "days",
  "start",
  "end",
  "map",
];

/**
 * Whether an address is the Topics landing whose first reads can start
 * early: the outcome bars of a grouping (or the first one), Past 7 days
 * against the previous 7, no filters, sort or measure of its own.
 */
export function landingAddress(params) {
  if (!params) return false;
  const view = params.get("view");
  if (view && view !== "bars") return false;
  return !OWN_CHOICES.some((name) => params.has(name));
}

/**
 * The landing's first reads, as the page asks for them once it has its
 * settings: the grouping's measures, its list and its cards (and, on How
 * users feel, the requests by frustrated share). `config` is the project's
 * Topics settings; `withWhy` whether the page reads releases. Null when
 * the page would not read them (Topics not live, Basic, no grouping).
 */
export function landingReads({ projectId, config, lens, withWhy, now }) {
  if (config?.status !== "live" || config.reading_mode === "basic") return null;
  const lenses = liveLenses(config);
  const chosen = lenses.find((entry) => entry.id === lens) ?? lenses[0];
  if (!chosen) return null;
  const scope = scopeParams({
    projectId,
    lens: chosen.id,
    range: reportWindow(DEFAULT_PERIOD, now),
    measure: defaultMeasureId(chosen.id),
    filters: [],
    compare: "prev7",
  });
  const reads = [
    ["measures", { project_id: projectId, lens: chosen.id }],
    ["overview", { ...scope, with_why: Boolean(withWhy) }],
    ["changes", scope],
  ];
  if (chosen.id === "feel")
    reads.push([
      "overview",
      { ...scope, lens: "want", measure: "frustrated_share", sort: "measure" },
    ]);
  return reads;
}

/**
 * The Topics landing's settings, its page's code and its first reads,
 * started as soon as the hub opens on a project's Topics rather than once
 * the project's details, the settings and the page's code have loaded one
 * after another (several seconds before any read). The reads use the keys
 * the page reads under, so it finds them under way or done. `landing`
 * false starts nothing.
 */
export function useEarlyOverviewRead(projectId, landing, params) {
  const client = useContext(QueryClientContext);
  const flag = useWhyExplainerFlag();
  const plain = Boolean(landing && projectId) && landingAddress(params);
  const lens = params?.get("lens") ?? null;
  useEffect(() => {
    if (!plain || !client || !flag.ready) return undefined;
    let gone = false;
    loadDashboard().catch(() => {});
    client
      .fetchQuery({
        queryKey: topicsKeys.config(projectId),
        queryFn: ({ signal }) => fetchTopicsConfig(projectId, signal, QUIET),
        meta: { errorHandled: true },
      })
      .then((config) => {
        if (gone) return;
        const reads = landingReads({
          projectId,
          config,
          lens,
          withWhy: flag.enabled,
          now: openingWindow(projectId),
        });
        for (const [kind, read] of reads ?? [])
          prefetchLiveRead(client, kind, read);
      })
      .catch(() => {});
    return () => {
      gone = true;
    };
  }, [client, projectId, plain, lens, flag.ready, flag.enabled]);
}
