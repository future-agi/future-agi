import React from "react";
import { useNavigate } from "react-router-dom";

import { paths } from "src/routes/paths";

import GatewayEmptyState from "./GatewayEmptyState";
import GatewayPageFrame from "./frame/GatewayPageFrame";

// An AI Gateway URL that matches no page: it stays in the console (the
// gateway rail and page frame), says in words that the page does not exist,
// and offers one way back to the overview. No HTTP code is shown.
export default function GatewayNotFound() {
  const navigate = useNavigate();
  return (
    <GatewayPageFrame title="Page not found" testId="gateway-not-found">
      <GatewayEmptyState
        icon="search"
        title="This AI Gateway page does not exist"
        description="The link may be out of date or mistyped."
        actionLabel="Go to overview"
        onAction={() => navigate(paths.dashboard.gateway.overview)}
      />
    </GatewayPageFrame>
  );
}
