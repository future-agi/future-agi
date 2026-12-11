import React from "react";
import { Navigate, Outlet } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { paths } from "src/routes/paths";
import { useInsightsHubFlag } from "./insightsHubFlag";

// Every /dashboard/insights route renders through this gate. With the
// insightsHub flag off the hub does not exist: its links open Observe. While
// PostHog is still loading this organization's flags it waits (up to a time
// limit), so a link from a flagged organization is not sent away on the
// first, pre-sign-in flags answer.
export default function InsightsHubGate() {
  const { enabled, ready } = useInsightsHubFlag();
  if (enabled) return <Outlet />;
  if (!ready) return <LoadingScreen />;
  return <Navigate to={paths.dashboard.observe} replace />;
}
