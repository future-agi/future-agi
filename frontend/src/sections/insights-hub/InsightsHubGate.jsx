import React from "react";
import { Navigate, Outlet } from "react-router-dom";
import { LoadingScreen } from "src/components/loading-screen";
import { paths } from "src/routes/paths";
import { useInsightsHubFlag } from "./insightsHubFlag";

// Every /dashboard/insights route renders through this gate. Insights Hub is
// on by default and resolves synchronously; when explicitly disabled via
// VITE_INSIGHTS_HUB=off, its links redirect to Observe.
export default function InsightsHubGate() {
  const { enabled, ready } = useInsightsHubFlag();
  if (enabled) return <Outlet />;
  if (!ready) return <LoadingScreen />;
  return <Navigate to={paths.dashboard.observe} replace />;
}
