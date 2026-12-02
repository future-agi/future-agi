import { useId, useMemo, useState } from "react";
import { Box, Button, Stack, Typography } from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import {
  ToolCallCard,
  ToolResultCard,
} from "src/components/tool-call/ToolCallCard";
import { useGetTraceDetail } from "src/api/project/trace-detail";

import { toolCallsOf, type TraceDetailResult } from "./sessionView";

export interface SessionToolCallsProps {
  traceId: string;
  // The same project SessionConversation receives, so this read shares the
  // trace-detail cache entry with the "Open trace" drawer.
  projectId: string | undefined;
}

const lineSx = { typography: "s1", color: "text.secondary" };

// One trace's tool calls in the session conversation, collapsed by default.
// The trace detail is read only once the section is expanded, so a long
// session never fetches every trace up front.
export default function SessionToolCalls({
  traceId,
  projectId,
}: SessionToolCallsProps) {
  const [expanded, setExpanded] = useState(false);
  const bodyId = useId();
  const { data, isSuccess, isError, refetch } = useGetTraceDetail(
    expanded ? traceId : null,
    { projectId },
  );
  const toolCalls = useMemo(
    () => toolCallsOf(data as TraceDetailResult | undefined),
    [data],
  );

  let body = null;
  if (expanded) {
    // Only a successful read can say there are no tool calls. A pending read,
    // including one that is paused (offline, or a cancelled first fetch, where
    // isLoading is false but there is still no data), keeps the loader.
    if (!isSuccess && !isError) {
      body = (
        <ContentSkeleton
          variant="panel"
          label="Loading tool calls"
          data-testid="session-tool-calls-loading"
        />
      );
    } else if (!isSuccess) {
      body = (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          data-testid="session-tool-calls-error"
        >
          <Typography sx={lineSx}>
            Couldn&apos;t load this trace&apos;s tool calls.
          </Typography>
          <Button size="small" variant="text" onClick={() => refetch()}>
            Retry
          </Button>
        </Stack>
      );
    } else if (toolCalls.length === 0) {
      body = (
        <Typography sx={lineSx} data-testid="session-tool-calls-empty">
          No tool calls in this trace
        </Typography>
      );
    } else {
      body = (
        <Stack spacing={0.5} data-testid="session-tool-calls-list">
          {toolCalls.map((call) => (
            <Box key={call.spanId}>
              <ToolCallCard
                toolCall={{ name: call.name, arguments: call.arguments }}
              />
              {call.result !== null && <ToolResultCard content={call.result} />}
            </Box>
          ))}
        </Stack>
      );
    }
  }

  return (
    <Box data-testid="session-tool-calls" data-trace-id={traceId}>
      <Button
        variant="text"
        size="small"
        color="inherit"
        startIcon={<Iconify icon="solar:toolbox-linear" width={16} />}
        endIcon={
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={16}
          />
        }
        aria-expanded={expanded}
        aria-controls={expanded ? bodyId : undefined}
        onClick={() => setExpanded((open) => !open)}
        data-testid="session-tool-calls-toggle"
      >
        Tool calls
      </Button>
      {expanded && (
        <Box id={bodyId} sx={{ pt: 0.5 }}>
          {body}
        </Box>
      )}
    </Box>
  );
}
