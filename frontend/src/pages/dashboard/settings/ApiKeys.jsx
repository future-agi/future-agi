import React from "react";
import { Navigate } from "react-router-dom";
import { paths } from "src/routes/paths";

// The old settings address for API keys opens the Keys page, where keys are
// created, copied once and revoked, so a saved link shows the same keys UI.
export default function ApiKeys() {
  return <Navigate to={paths.dashboard.keys} replace />;
}
