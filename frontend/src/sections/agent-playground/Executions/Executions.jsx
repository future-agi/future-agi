import React, { useState, useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Divider, Stack, Typography } from "@mui/material";
import { useParams } from "react-router-dom";
import { useGetExecutions } from "src/api/agent-playground/agent-playground";
import ExecutionsList from "./ExecutionsList";
import ExecutionDetailView from "./ExecutionDetailView";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import { getInlineLoadErrorMessage } from "src/utils/errorUtils";

export default function Executions() {
  const { agentId } = useParams();
  return <AgentExecutions key={agentId} agentId={agentId} />;
}

function AgentExecutions({ agentId }) {
  const [chosenExecutionId, setChosenExecutionId] = useState(null);

  const {
    data,
    isLoading,
    isError,
    error,
    refetch,
    isRefetching,
    isFetchingNextPage,
    fetchNextPage,
    hasNextPage,
  } = useGetExecutions(agentId, { meta: { errorHandled: true } });

  const executions = useMemo(
    () =>
      (data?.pages ?? []).flatMap((page) =>
        (page.data?.result?.executions ?? []).map((e) => ({
          id: e.id,
          status: e.status?.toLowerCase(),
          startedAt: e.started_at,
          completedAt: e.completed_at,
        })),
      ),
    [data],
  );

  const selectedExecutionId = chosenExecutionId ?? executions[0]?.id;

  if (isLoading) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height: "100%",
        }}
      >
        <ContentSkeleton variant="rows" />
      </Box>
    );
  }

  if (isError && !data) {
    return (
      <ErrorState
        role="alert"
        title="Couldn't load executions"
        detail={getInlineLoadErrorMessage(error, "Try again in a moment.")}
        onRetry={() => refetch()}
        retrying={isRefetching}
      />
    );
  }

  if (executions.length === 0) {
    return (
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          height: "100%",
          flexDirection: "column",
          gap: 1,
        }}
      >
        <Typography typography="m3" color="text.disabled">
          No executions yet
        </Typography>
        <Typography typography="s2" color="text.secondary">
          Run your workflow from the Agent Builder to see results here
        </Typography>
      </Box>
    );
  }

  return (
    <Stack direction="row" height="100%">
      <Box
        sx={{
          width: "230px",
          flexShrink: 0,
          height: "100%",
          display: "flex",
          flexDirection: "column",
        }}
      >
        <ExecutionsList
          executions={executions}
          selectedExecutionId={selectedExecutionId}
          onExecutionChange={setChosenExecutionId}
          isFetchingNextPage={isFetchingNextPage}
          fetchNextPage={fetchNextPage}
          hasNextPage={hasNextPage}
        />
      </Box>
      <Divider orientation="vertical" />
      <ExecutionDetailView
        graphId={agentId}
        executionId={selectedExecutionId}
      />
    </Stack>
  );
}

AgentExecutions.propTypes = { agentId: PropTypes.string.isRequired };
