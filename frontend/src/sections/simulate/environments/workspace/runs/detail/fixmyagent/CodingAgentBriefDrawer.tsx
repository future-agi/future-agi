import { useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";
import { useQuery } from "@tanstack/react-query";

import Iconify from "src/components/iconify";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import {
  codingAgentPrompt,
  getCodingAgentBrief,
} from "src/api/simulate-environments/codingAgent";

import SideDrawer from "../../../../components/SideDrawer";
import {
  copyPrompt,
  readFailure,
  setupUrl,
} from "../../../improvements/useCopyForCodingAgent";
import {
  FIX_WITH_CODING_AGENT,
  attemptsLine,
  codingAgentBriefKey,
} from "./codingAgentBrief";

const COPIED_MS = 2000;

interface BriefBodyProps {
  sourceRunId: string;
}

// Mounted only while the drawer is open, so each open reads the brief afresh: an
// attempt sent from the CLI changes how many are left.
function BriefBody({ sourceRunId }: BriefBodyProps) {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: codingAgentBriefKey(sourceRunId),
    queryFn: () => getCodingAgentBrief(sourceRunId),
    staleTime: 0,
    gcTime: 0,
    // A failed background read would show an error over a brief still copyable.
    refetchOnWindowFocus: false,
    meta: { errorHandled: true },
  });
  const [copied, setCopied] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout>>();
  useEffect(() => () => clearTimeout(timer.current), []);

  const blocked = data?.blocked ?? null;
  // What is shown is exactly what is copied.
  const prompt = data && !blocked ? codingAgentPrompt(data, setupUrl()) : null;

  const copy = async () => {
    if (!prompt) return;
    if (!(await copyPrompt(prompt))) return;
    setCopied(true);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(false), COPIED_MS);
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
            The brief for this run. Paste it into your coding agent: it writes
            the fix in your repo and sends each attempt back.
          </Typography>
        </Box>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!prompt}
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
        {isLoading && <ContentSkeleton variant="panel" />}
        {error && (
          <ErrorState
            title="Couldn't read the brief"
            detail={readFailure(error)}
            onRetry={() => refetch()}
            sx={{ py: 2 }}
          />
        )}
        {blocked && (
          <Alert
            severity="warning"
            icon={<Iconify icon="solar:danger-triangle-linear" width={16} />}
          >
            <Typography sx={{ typography: "s2" }}>{blocked.message}</Typography>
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
          {attemptsLine(data?.attempts)}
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
  return (
    <SideDrawer open={open} onClose={onClose} width={570}>
      {open && <BriefBody sourceRunId={sourceRunId} />}
    </SideDrawer>
  );
}
