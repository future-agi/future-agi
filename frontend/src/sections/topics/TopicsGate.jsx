import React from "react";
import { Navigate, Outlet } from "react-router-dom";
import CapabilityGate from "src/components/capability-gate";
import { CAPABILITY } from "src/hooks/useCapabilities";
import { LoadingScreen } from "src/components/loading-screen";
import { paths } from "src/routes/paths";
import { useTopicsTabFlag } from "./topicsTabFlag";

export default function TopicsGate() {
  const flag = useTopicsTabFlag();
  if (!flag.ready) return <LoadingScreen />;
  if (!flag.enabled) return <Navigate replace to={paths.dashboard.observe} />;
  return (
    <CapabilityGate feature={CAPABILITY.INSIGHTS}>
      <Outlet />
    </CapabilityGate>
  );
}
