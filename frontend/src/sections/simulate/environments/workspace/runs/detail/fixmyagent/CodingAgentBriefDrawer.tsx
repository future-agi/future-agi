import { useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { useQuery, useQueryClient } from "@tanstack/react-query";

import Iconify from "src/components/iconify";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import {
  type EpochSocketEvent,
  useEpochSocket,
} from "src/hooks/useEpochSocket";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  codingAgentPrompt,
  getCodingAgentBrief,
  isActiveEpochBlocker,
  isBriefCopyable,
} from "src/api/simulate-environments/codingAgent";
import {
  CODING_AGENT_BRIEF_GC_MS,
  CODING_AGENT_BRIEF_STALE_MS,
  codingAgentBriefKey,
  invalidateCodingAgentBrief,
} from "src/api/simulate-environments/codingAgentBriefKey";
import {
  FIX_LIVE_STATES,
  fixRunsKey,
  listFixRuns,
} from "src/api/simulate-environments/fixRuns";

import SideDrawer from "../../../../components/SideDrawer";
import {
  copyFeedback,
  copyPrompt,
  readFailure,
  setupUrl,
  useCopiedFlash,
} from "../../../improvements/useCopyForCodingAgent";
import { FIX_WITH_CODING_AGENT, attemptsLine } from "./codingAgentBrief";

const LIVE_STATES = [...FIX_LIVE_STATES];

const activeEpochBriefNote = (code: string) =>
  code === "issue_epoch_measuring"
    ? "An Epoch is starting in this environment. You can copy this brief and start fixing in your coding agent now without affecting it. Submitting your fix as a candidate becomes available after that Epoch finishes."
    : "An Epoch is running in this environment. You can copy this brief and start fixing in your coding agent now without affecting the running Epoch. Submitting your fix as a candidate becomes available after that Epoch finishes.";

interface BriefBodyProps {
  sourceRunId: string;
  active: boolean;
}

// Stays mounted while the drawer slides out so closing never flashes an empty
// panel, and remounts on each open so refetchOnMount: "always" reads afresh
// (and keeps Copy disabled until fresh).
function BriefBody({ sourceRunId, active }: BriefBodyProps) {
  const queryClient = useQueryClient();
  const seenStatesRef = useRef<Map<string, string>>(new Map());
  const { data, isLoading, isFetching, isFetchedAfterMount, error, refetch } =
    useQuery({
      queryKey: codingAgentBriefKey(sourceRunId),
      queryFn: () => getCodingAgentBrief(sourceRunId),
      staleTime: CODING_AGENT_BRIEF_STALE_MS,
      gcTime: CODING_AGENT_BRIEF_GC_MS,
      refetchOnMount: "always",
      // A failed focus refetch would hide an already verified brief.
      refetchOnWindowFocus: false,
      meta: { errorHandled: true },
    });
  const { copied, flash } = useCopiedFlash();

  // Never show or copy cached data underneath a failed refetch.
  const briefData = error ? undefined : data;
  const blocked = briefData?.blocked ?? null;
  const copyable = isBriefCopyable(briefData);
  const activeEpoch = copyable && isActiveEpochBlocker(blocked);
  const envId = data?.environment?.id ?? "";

  useEpochSocket({
    enabled: active && Boolean(envId),
    onEvent: (msg: EpochSocketEvent) => {
      if (msg.type === "reconnected") {
        invalidateCodingAgentBrief(queryClient, { sourceRunId });
        return;
      }
      if (msg.type === "issue_epoch_update") {
        if (
          msg.data.environment_id &&
          String(msg.data.environment_id) !== String(envId)
        ) {
          return;
        }
        invalidateCodingAgentBrief(queryClient, { sourceRunId });
        return;
      }
      if (msg.type !== "epoch_update") return;
      if (
        msg.data.environment_id &&
        String(msg.data.environment_id) !== String(envId)
      ) {
        return;
      }
      const fixId = msg.data.fix_run_id ? String(msg.data.fix_run_id) : "";
      const nextState = msg.data.state ? String(msg.data.state) : "";
      if (fixId && nextState) {
        const prevState = seenStatesRef.current.get(fixId);
        if (prevState === nextState) return;
        seenStatesRef.current.set(fixId, nextState);
      }
      invalidateCodingAgentBrief(queryClient, { sourceRunId });
    },
  });
  const activeFixesQuery = useQuery({
    queryKey: fixRunsKey(envId, 0, 1, LIVE_STATES),
    queryFn: () =>
      listFixRuns(envId, { page: 1, limit: 1, states: LIVE_STATES }),
    enabled:
      activeEpoch && blocked?.code === "fix_run_active" && Boolean(envId),
    meta: { errorHandled: true },
  });
  const runningFixId = activeFixesQuery.data?.results?.[0]?.id ?? "";
  const runningEpochHref =
    envId && runningFixId
      ? paths.dashboard.simulate.environments.improvement(envId, runningFixId)
      : null;

  // What is shown is exactly what is copied. Wait for mount revalidation and
  // any in-flight refresh to finish so Copy never uses stale attempts or locks.
  const prompt =
    copyable && briefData ? codingAgentPrompt(briefData, setupUrl()) : null;
  const canCopy = Boolean(prompt && isFetchedAfterMount && !isFetching);

  const copy = async () => {
    if (canCopy && prompt && (await copyPrompt(prompt, copyFeedback(blocked)))) {
      flash();
    }
  };

  return (
    <Stack sx={{ height: "100%", minHeight: 0 }}>
      {/* The drawer's close-X is the SideDrawer's, so the header leaves room for it. */}
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        sx={{
          px: 2.5,
          py: 2,
          pr: 6,
          borderBottom: "1px solid",
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "m2", fontWeight: 500 }}>
            {FIX_WITH_CODING_AGENT}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Paste this run&apos;s brief into your coding agent. It fixes your
            repo and submits up to 4 candidates via the Future AGI MCP or{" "}
            <code>fagi</code> CLI.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!canCopy}
          onClick={copy}
          startIcon={
            <Iconify
              icon={
                copied
                  ? "solar:check-circle-linear"
                  : "solar:clipboard-text-linear"
              }
              width={14}
            />
          }
          sx={{ flexShrink: 0 }}
        >
          {copied ? "Copied" : "Copy brief"}
        </Button>
      </Stack>

      <Box
        sx={{
          px: 2.5,
          py: 2,
          flex: 1,
          minHeight: 0,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {(isLoading || (Boolean(error) && isFetching)) && (
          <Stack
            spacing={1.5}
            data-testid="coding-agent-brief-loading"
            sx={{
              p: 2,
              flex: 1,
              minHeight: 0,
              overflow: "hidden",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Preparing brief…
            </Typography>
            <ContentSkeleton
              variant="rows"
              rows={6}
              label="Preparing brief"
            />
          </Stack>
        )}
        {error && !isFetching && (
          <ErrorState
            title="Couldn't read the brief"
            detail={readFailure(error)}
            onRetry={() => refetch()}
            sx={{ py: 2 }}
          />
        )}
        {blocked && (
          <Alert
            severity={activeEpoch ? "info" : "warning"}
            icon={
              <Iconify
                icon={
                  activeEpoch
                    ? "solar:info-circle-linear"
                    : "solar:danger-triangle-linear"
                }
                width={16}
              />
            }
            data-testid={
              activeEpoch
                ? "coding-agent-active-epoch-alert"
                : "coding-agent-blocked-alert"
            }
            sx={{ mb: prompt ? 1.5 : 0, flexShrink: 0 }}
          >
            <Stack spacing={1} alignItems="flex-start">
              <Typography sx={{ typography: "s2" }}>
                {activeEpoch
                  ? activeEpochBriefNote(blocked.code)
                  : blocked.message}
              </Typography>
              {activeEpoch && runningEpochHref && (
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  component={RouterLink}
                  href={runningEpochHref}
                  endIcon={
                    <Iconify icon="solar:arrow-right-linear" width={14} />
                  }
                  data-testid="open-running-epoch-link"
                >
                  Open running epoch
                </Button>
              )}
            </Stack>
          </Alert>
        )}
        {prompt && (
          <Box
            component="pre"
            data-testid="coding-agent-brief"
            sx={{
              m: 0,
              p: 1.5,
              flex: 1,
              minWidth: 0,
              overflow: "auto",
              typography: "s2",
              fontFamily: "monospace",
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            {prompt}
          </Box>
        )}
      </Box>

      <Box
        sx={{
          px: 2.5,
          py: 2,
          flexShrink: 0,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {attemptsLine(briefData?.attempts)}
        </Typography>
      </Box>
    </Stack>
  );
}

interface CodingAgentBriefDrawerProps {
  open: boolean;
  onClose: () => void;
  sourceRunId: string;
}

// "Fix with your coding agent": the run's brief, shown before it is copied, and
// who pays for checking the attempts. The caller shows it only on a finished run
// while coding-agent attempts are on.
export default function CodingAgentBriefDrawer({
  open,
  onClose,
  sourceRunId,
}: CodingAgentBriefDrawerProps) {
  const [mounted, setMounted] = useState(open);
  const [openSeq, setOpenSeq] = useState(open ? 1 : 0);
  const prevOpenRef = useRef(open);

  useEffect(() => {
    if (open && !prevOpenRef.current) {
      setMounted(true);
      setOpenSeq((seq) => seq + 1);
    }
    prevOpenRef.current = open;
  }, [open]);

  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      onExited={() => setMounted(false)}
      width={570}
    >
      {(open || mounted) && (
        <BriefBody key={openSeq} sourceRunId={sourceRunId} active={open} />
      )}
    </SideDrawer>
  );
}
