import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import React, { useEffect } from "react";
import { Box } from "@mui/material";
import axios, { endpoints } from "src/utils/axios";
import ContentSkeleton from "src/components/content-skeleton";
import ListLoadError from "src/sections/common/ux/ListLoadError";
import AgentListView from "./AgentListView";
import AgentEmptyState from "./AgentEmptyState";
import { resetAgentListGridStore } from "./store";

export default function AgentView({ embedded = false }) {
  const { data, isLoading, isError, isPaused, error, refetch } = useQuery({
    // A failed read shows the inline error below, so it raises no toast.
    meta: { errorHandled: true },
    queryKey: ["agent-playground", "graphs", { page: 1 }],
    queryFn: () =>
      axios.get(endpoints.agentPlayground.listGraphs, {
        params: { page_number: 1, page_size: 1 },
      }),
  });

  const hasData = data?.data?.result?.graphs?.length > 0;

  useEffect(() => {
    return () => {
      resetAgentListGridStore();
    };
  }, []);

  if (isLoading) {
    return <ContentSkeleton variant="rows" label="Loading agents" />;
  }

  // A first load that failed, or is waiting for a connection, says nothing
  // about whether agents exist, so it must not read as "No agents yet" with
  // a Create agent button.
  if (!data && (isError || isPaused)) {
    return (
      <Box
        data-testid="agents-probe-error"
        sx={{ display: "flex", flexDirection: "column", flex: 1 }}
      >
        <ListLoadError thing="agents" error={error} onRetry={() => refetch()} />
      </Box>
    );
  }

  return hasData ? <AgentListView embedded={embedded} /> : <AgentEmptyState />;
}

AgentView.propTypes = { embedded: PropTypes.bool };
