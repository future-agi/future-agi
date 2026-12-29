import React from "react";
import { Helmet } from "react-helmet-async";
import RouteErrorBoundary from "src/components/route-error-boundary";
import AgentDetailsView from "src/sections/agents/AgentDetailsView";

const AgentDetails = () => {
  return (
    <>
      <Helmet>
        <title>Agent Definition Details</title>
      </Helmet>
      <RouteErrorBoundary>
        <AgentDetailsView />
      </RouteErrorBoundary>
    </>
  );
};

export default AgentDetails;
