import React from "react";
import { useParams } from "react-router-dom";
import GatewayRedirect from "src/sections/gateway/shell/GatewayRedirect";
import { budgetsTabTarget } from "./budgetsTabTargets";

// Sends an old /budgets/:tab URL to the page that shows what the tab showed
// (budgetsTabTargets.js), keeping the query and the hash.
export default function BudgetsTabRedirect() {
  const { tab } = useParams();
  return <GatewayRedirect to={budgetsTabTarget(tab)} />;
}
