import PropTypes from "prop-types";
import React from "react";
import { Navigate, useLocation, useParams } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { useInsightsHubFlag } from "./insightsHubFlag";
import { hubPath } from "./insightsHubLinks";

// With the Insights hub on, the hub is the only home of Ask and Reports
// (today's Insights), so Observe's own Ask and Insights pages open the same
// project's hub tab. The rest of the address stays (the report, run,
// category, example, question and hand-off seed), so a bookmark or a shared
// link still opens what it named. Observe's `tab` parameter only told
// Observe's tab bar what to highlight, so it is dropped.
//
// While PostHog is still loading this organization's flags it waits, as
// InsightsHubGate does, so a flagged organization's link does not show the
// Observe page and then jump. With the flag off the Observe page renders as it
// always has.
export default function ObserveToHub({ tab, children }) {
  const { enabled, ready } = useInsightsHubFlag();
  const { observeId } = useParams();
  const { search, hash, state } = useLocation();
  if (!enabled && !ready) return <LoadingScreen />;
  if (!enabled || !observeId) return children;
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
  tab: PropTypes.string.isRequired,
  children: PropTypes.node,
};
