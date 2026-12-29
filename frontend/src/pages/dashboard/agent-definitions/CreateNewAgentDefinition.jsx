import React from "react";
import { Helmet } from "react-helmet-async";
import RouteErrorBoundary from "src/components/route-error-boundary";
import CreateNewAgentDefinitionView from "src/sections/agents/CreateNewAgentDefinitionView";

const CreateNewAgentDefinition = () => {
  return (
    <>
      <Helmet>
        <title>Agent Definition Details</title>
      </Helmet>
      <RouteErrorBoundary>
        <CreateNewAgentDefinitionView />
      </RouteErrorBoundary>
    </>
  );
};

export default CreateNewAgentDefinition;
