import PropTypes from "prop-types";
import React from "react";
import { Navigate, useLocation, useParams } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { useInsightsHubFlag } from "./insightsHubFlag";
import { HUB_TABS, hubPath } from "./insightsHubLinks";

// With the Insights hub on, the hub is the only home of Ask and Reports
// (today's Insights), so Observe's own Ask and Insights pages open the same
// project's hub tab. The rest of the address stays (the report, run,
// category, example, question and hand-off seed), so a bookmark or a shared
// link still opens what it named. Observe's `tab` parameter only told
// Observe's tab bar what to highlight, so it is dropped.
//
// It wraps the Observe project page, so it decides before that page mounts:
// once mounted, the page writes `tab=` to the address and would pull a
// redirect made from inside it back to Observe.
//
// While PostHog is still loading this organization's flags it waits, as
// InsightsHubGate does, so a flagged organization's link does not show the
// Observe page and then jump. With the flag off every Observe page renders as
// it always has.

// Observe's page segment -> the hub tab that is now its home.
export const HUB_TAB_OF_OBSERVE_PAGE = Object.freeze({
  insights: HUB_TABS.REPORTS,
  ask: HUB_TABS.ASK,
});

const OBSERVE_PAGE = /^\/dashboard\/observe\/[^/]+\/([^/]+)\/?$/;

export default function ObserveToHub({ children }) {
  const { enabled, ready } = useInsightsHubFlag();
  const { observeId } = useParams();
  const { pathname, search, hash, state } = useLocation();
  const segment = OBSERVE_PAGE.exec(pathname)?.[1];
  const tab = segment ? HUB_TAB_OF_OBSERVE_PAGE[segment] : undefined;
  if (!tab || !observeId) return children;
  if (!enabled && !ready) return <LoadingScreen />;
  if (!enabled) return children;
  const params = new URLSearchParams(search);
  params.delete("tab");
  const query = params.toString();
  return (
    <Navigate
      replace
      to={{
        pathname: hubPath(observeId, tab),
        search: query ? `?${query}` : "",
        hash,
      }}
      state={state}
    />
  );
}

ObserveToHub.propTypes = {
  children: PropTypes.node,
};
