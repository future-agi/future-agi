import PropTypes from "prop-types";
import { useMemo, useRef, useState } from "react";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Select,
  Skeleton,
  Stack,
  Tab,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { CustomTabs } from "src/components/tabs/tabs";
import { useAttempt, useAttemptLog } from "src/api/rl-training/runDetail";
import { LogViewer } from "src/sections/simulate/components/logs";
import SideDrawer from "../../components/SideDrawer";
import ChatTranscriptPane from "../runs/detail/ChatTranscriptPane";
import { RlLoadError } from "./RlHelpDrawer";
import RlReplay from "./RlReplay";
import { TextLink } from "./RlTrainingGuide";
import { RlTabEmpty } from "./runView/RlTabStates";
import { RL_ATTEMPT_COPY, RL_RESULT_COLOR, toolOutput } from "./rl.constants";

const COPY = RL_ATTEMPT_COPY;
const bar = { bgcolor: "divider" };

// The attempt's own lines as one step of the log viewer; kind and id name the download.
const logOf = (ref, lines) => ({
  kind: "attempt",
  sandbox: { id: ref },
  steps: [
    {
      id: ref,
      label: COPY.logStep,
      status: lines.some((line) => line.level === "error") ? "failed" : "done",
      lines: lines.map((line, index) => ({
        id: `${ref}-${index}`,
        ts: line.at,
        level: line.level,
        text: line.text,
        source: "system",
      })),
    },
  ],
});

// The grade: each pass rule met or not, or why it wasn't scored (never a 0).
function AttemptResult({ attempt }) {
  const label = COPY.results[attempt.result] ?? attempt.result;
  const reason = attempt.notScoredReason
    ? COPY.reasons[attempt.notScoredReason] ?? attempt.notScoredReason
    : null;
  // A cancelled attempt's reason is "Cancelled" too: said once.
  const why = reason === label ? null : reason;
  const ruleState = (held) =>
    held == null ? COPY.notChecked : held ? COPY.met : COPY.notMet;
  return (
    <Stack spacing={1} sx={{ px: 2.5, pt: 2, pb: 1 }}>
      <Typography
        sx={{
          typography: "s2",
          fontWeight: "fontWeightSemiBold",
          color: RL_RESULT_COLOR[attempt.result],
        }}
      >
        {label}
      </Typography>
      {(why || attempt.result === "not_scored") && (
        <Typography
          sx={{
            typography: "s2",
            color: "text.secondary",
            overflowWrap: "anywhere",
          }}
        >
          {why || COPY.noReason}
        </Typography>
      )}
      {attempt.result !== "not_scored" && attempt.rules.length > 0 && (
        <Stack spacing={0.5} aria-label={COPY.rules}>
          {attempt.rules.map((rule) => (
            <Stack
              key={rule.ruleId}
              direction="row"
              alignItems="center"
              spacing={1}
            >
              <Iconify
                icon={
                  rule.held === false
                    ? "solar:close-circle-linear"
                    : "solar:check-circle-linear"
                }
                width={14}
                sx={{
                  flexShrink: 0,
                  color:
                    rule.held == null
                      ? "text.tertiary"
                      : rule.held
                        ? "status.success.fg"
                        : "status.danger.fg",
                }}
              />
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.secondary",
                  flex: 1,
                  minWidth: 0,
                  overflowWrap: "anywhere",
                }}
              >
                {rule.name}
              </Typography>
              <Typography
                sx={{
                  typography: "s3",
                  flexShrink: 0,
                  color:
                    rule.held === false ? "status.danger.fg" : "text.tertiary",
                }}
              >
                {ruleState(rule.held)}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
    </Stack>
  );
}
AttemptResult.propTypes = { attempt: PropTypes.object.isRequired };

/*
  Laid out like AttemptResult over ChatTranscriptPane (the agent's kind isn't known yet):
  the result, its rules (or the one reason line of an unscored row), the 28px search row,
  then turns with no gap between them.
*/
function ReplaySkeleton({ result }) {
  return (
    <Box aria-busy="true" data-testid="rl-attempt-skeleton">
      <Stack spacing={1} sx={{ px: 2.5, pt: 2, pb: 1 }}>
        <Skeleton variant="rounded" width={64} height={16} sx={bar} />
        {result === "not_scored" ? (
          <Skeleton variant="rounded" width="60%" height={16} sx={bar} />
        ) : (
          <Stack spacing={0.5}>
            {[160, 140, 180].map((width) => (
              <Stack
                key={width}
                direction="row"
                alignItems="center"
                spacing={1}
              >
                <Skeleton variant="circular" width={16} height={16} sx={bar} />
                <Skeleton
                  variant="rounded"
                  width={width}
                  height={16}
                  sx={bar}
                />
              </Stack>
            ))}
          </Stack>
        )}
      </Stack>
      <Box sx={{ px: 0.5 }}>
        <Stack direction="row" spacing={1} sx={{ px: 2, py: 1.25 }}>
          <Skeleton variant="rounded" height={28} sx={{ ...bar, flex: 1 }} />
          <Skeleton variant="rounded" width={192} height={28} sx={bar} />
        </Stack>
        <Stack sx={{ px: 2, pb: 2 }}>
          {["90%", "70%", "90%", "70%"].map((width, index) => (
            <Stack key={index} spacing={1} sx={{ px: 1.75, py: 1.25 }}>
              <Skeleton variant="rounded" width={90} height={12} sx={bar} />
              <Skeleton variant="rounded" width={width} height={16} sx={bar} />
            </Stack>
          ))}
        </Stack>
      </Box>
    </Box>
  );
}
ReplaySkeleton.propTypes = { result: PropTypes.string };

// Laid out like the log viewer's toolbar, then the one open step with its name and lines.
// The viewer's own toolbar, disabled (compact: icon buttons; full: labelled buttons), so
// only the lines change when the log lands.
const LOG_ICON_BTN_SX = {
  width: 32,
  height: 32,
  flexShrink: 0,
  borderRadius: 0.75,
  border: "1px solid",
  borderColor: "divider",
  color: "text.secondary",
};

function LogSkeleton({ compact }) {
  const levelSelect = (
    <Select
      size="small"
      value="all"
      disabled
      inputProps={{ "aria-label": "Log level filter" }}
      sx={{ typography: "s2", height: 32, flexShrink: 0 }}
    >
      <MenuItem value="all">All levels</MenuItem>
    </Select>
  );
  return (
    <Stack spacing={1.5} aria-busy="true" data-testid="rl-attempt-skeleton">
      {compact ? (
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <FormSearchField
            searchQuery=""
            onChange={() => {}}
            size="small"
            placeholder="Search the log"
            disabled
            sx={{ flex: 1, minWidth: 0 }}
          />
          {levelSelect}
          <IconButton
            size="small"
            disabled
            aria-label="First error"
            sx={LOG_ICON_BTN_SX}
          >
            <Iconify icon="solar:danger-circle-linear" width={14} />
          </IconButton>
          <IconButton
            size="small"
            disabled
            aria-label="Download"
            sx={LOG_ICON_BTN_SX}
          >
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          </IconButton>
        </Stack>
      ) : (
        <Stack direction="row" alignItems="center" spacing={1}>
          <FormSearchField
            searchQuery=""
            onChange={() => {}}
            size="small"
            placeholder="Search the log"
            disabled
            sx={{ width: 220 }}
          />
          {levelSelect}
          <Box sx={{ flex: 1 }} />
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled
            startIcon={<Iconify icon="solar:danger-circle-linear" width={13} />}
          >
            First error
          </Button>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            disabled
            startIcon={
              <Iconify icon="solar:download-minimalistic-linear" width={13} />
            }
          >
            Download
          </Button>
        </Stack>
      )}
      <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1 }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ px: 1.5, height: 36 }}
        >
          <Box sx={{ width: 12, flexShrink: 0 }} />
          <Skeleton variant="circular" width={14} height={14} sx={bar} />
          <Typography sx={{ typography: "s1", fontWeight: "fontWeightMedium" }}>
            {COPY.logStep}
          </Typography>
        </Stack>
        <Box sx={{ pb: 1 }}>
          {["40%", "55%", "30%"].map((width) => (
            <Stack
              key={width}
              direction="row"
              alignItems="center"
              sx={{ px: 1.5, height: 20 }}
            >
              <Skeleton variant="rounded" width={width} height={12} sx={bar} />
            </Stack>
          ))}
        </Box>
      </Box>
    </Stack>
  );
}

LogSkeleton.propTypes = { compact: PropTypes.bool };

// One attempt's log from attempts/<ref>/log/: a skeleton shaped like it, its error with Try
// again, the viewer, or "No log" when none was kept. compact fits the toolbar in a narrow pane.
export function RlAttemptLog({
  envId,
  attemptId,
  enabled = true,
  compact = false,
  maxHeight = null,
  footer = null,
}) {
  const logQuery = useAttemptLog(envId, attemptId, { enabled });
  const log = useMemo(
    () =>
      logQuery.data?.lines.length
        ? logOf(attemptId, logQuery.data.lines)
        : null,
    [attemptId, logQuery.data],
  );
  if (logQuery.isError && logQuery.data === undefined) {
    return (
      <RlLoadError
        title={COPY.loadError}
        error={logQuery.error}
        onRetry={() => logQuery.refetch()}
      />
    );
  }
  if (logQuery.data === undefined) return <LogSkeleton compact={compact} />;
  if (!log) return <RlTabEmpty>{COPY.noLog}</RlTabEmpty>;
  return (
    <Stack spacing={1}>
      <LogViewer log={log} hideFacts compact={compact} maxHeight={maxHeight} />
      {logQuery.data.truncated && (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {COPY.truncated}
        </Typography>
      )}
      {footer}
    </Stack>
  );
}
RlAttemptLog.propTypes = {
  envId: PropTypes.string.isRequired,
  attemptId: PropTypes.string.isRequired,
  enabled: PropTypes.bool,
  compact: PropTypes.bool,
  maxHeight: PropTypes.number,
  footer: PropTypes.node,
};

function ReplayPointer({ kind, onReplay }) {
  return (
    <Typography
      sx={{
        typography: "s2",
        color: "text.secondary",
        "& button": { mr: 0.25 },
        "& button:focus-visible": { outlineOffset: 0 },
      }}
    >
      {kind === "outside_agent" && `${COPY.toolCallsOnly} `}
      {COPY.seeConversation}{" "}
      <TextLink onClick={onReplay}>{COPY.tabs.replay}</TextLink>.
    </Typography>
  );
}
ReplayPointer.propTypes = {
  kind: PropTypes.string,
  onReplay: PropTypes.func.isRequired,
};

// The replay in the run transcript's turn shape: a tool item names its call and shows its output.
const turnsOf = (replay) =>
  replay.map((item) =>
    item.role === "tool"
      ? {
          role: "tool",
          toolLabel: item.tool,
          text: toolOutput(item.output),
          toolCalls: [{ name: item.tool, arguments: item.arguments }],
        }
      : { role: item.role, text: item.text },
  );

// One ordered replay: a hosted agent's as the run transcript, an outside agent's as steps.
function ReplayBody({ attempt }) {
  const { replay } = attempt;
  let body;
  if (replay.length && attempt.kind === "hosted_agent") {
    // The pane pads 16px; 4px more lines it up with the header's 20px.
    body = (
      <Box sx={{ px: 0.5 }}>
        <ChatTranscriptPane
          turns={turnsOf(replay)}
          participants={[]}
          hasCustomer
        />
      </Box>
    );
  } else if (replay.length) {
    body = (
      <Box sx={{ px: 2.5, pt: 1, pb: 2 }}>
        <RlReplay steps={replay} />
      </Box>
    );
  } else {
    body = (
      <Box sx={{ px: 2.5, pt: 1, pb: 2 }}>
        <RlTabEmpty>{COPY.noReplay}</RlTabEmpty>
      </Box>
    );
  }
  return (
    <>
      <AttemptResult attempt={attempt} />
      {body}
    </>
  );
}
ReplayBody.propTypes = { attempt: PropTypes.object.isRequired };

/*
  One attempt, from an Attempts row: its grade and replay, and its log. The log is
  its own read; has_log false keeps the tab away, and a log that wasn't kept reads as none.
*/
export default function RlAttemptDrawer({ envId, attempt, open, onClose }) {
  // The tab belongs to the attempt it was picked on; another attempt opens on Replay.
  const [picked, setPicked] = useState({ id: null, tab: "replay" });
  const replayTabRef = useRef(null);
  const query = useAttempt(envId, attempt?.id, { enabled: open });
  const data = query.data;
  // Shown only once the read says, never shown then taken away. Older attempts send
  // no hasLog, so the tab stays and its read may say no log.
  const withLog = data !== undefined && data.hasLog !== false;
  const asked = picked.id === attempt?.id ? picked.tab : "replay";
  const tab = asked === "logs" && withLog ? "logs" : "replay";
  const title = data?.title ?? attempt?.scenarioName ?? "";
  // A row without a round or checkpoint takes them from the attempt read.
  const subtitle = attempt
    ? COPY.subtitle({
        ...attempt,
        round: attempt.round ?? data?.round,
        checkpoint: attempt.checkpoint ?? data?.checkpoint,
      })
    : "";

  const pick = (next) => setPicked({ id: attempt?.id, tab: next });
  const showReplay = () => {
    pick("replay");
    replayTabRef.current?.focus();
  };

  let body;
  if (query.isError && !data) {
    body = (
      <Box sx={{ px: 2.5, py: 2 }}>
        <RlLoadError
          title={COPY.loadError}
          error={query.error}
          onRetry={() => query.refetch()}
        />
      </Box>
    );
  } else if (tab === "replay") {
    body = data ? (
      <ReplayBody attempt={data} />
    ) : (
      <ReplaySkeleton result={attempt?.result} />
    );
  } else {
    body = (
      <Box sx={{ px: 2.5, py: 2 }}>
        <RlAttemptLog
          envId={envId}
          attemptId={attempt.id}
          enabled={open}
          compact
          footer={
            data.replay.length > 0 && (
              <ReplayPointer kind={data.kind} onReplay={showReplay} />
            )
          }
        />
      </Box>
    );
  }

  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      width={{ xs: "100%", md: 640 }}
      hideClose
    >
      <Stack
        role="dialog"
        aria-label={title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <OverflowTooltip title={title}>
              <Typography
                component="h2"
                noWrap
                sx={{ typography: "m1", fontWeight: "fontWeightSemiBold" }}
              >
                {title}
              </Typography>
            </OverflowTooltip>
            <OverflowTooltip title={subtitle}>
              <Typography
                noWrap
                sx={{ typography: "s1", color: "text.tertiary" }}
              >
                {/* Holds its line until the attempt read lands. */}
                {subtitle || "\u00A0"}
              </Typography>
            </OverflowTooltip>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label={COPY.close}>
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Stack>
        {/* The inset lives here so the tab rail still spans the drawer's full width. */}
        <Box
          sx={{
            px: 2.5,
            flexShrink: 0,
            boxShadow: (theme) => `inset 0 -1px 0 ${theme.palette.divider}`,
          }}
        >
          <CustomTabs
            value={tab}
            onChange={(_, next) => pick(next)}
            sx={{ boxShadow: "none" }}
          >
            <Tab ref={replayTabRef} value="replay" label={COPY.tabs.replay} />
            {withLog && <Tab value="logs" label={COPY.tabs.logs} />}
          </CustomTabs>
        </Box>
        <Box key={tab} sx={{ flex: 1, minHeight: 0, overflowY: "auto" }}>
          {body}
        </Box>
      </Stack>
    </SideDrawer>
  );
}
RlAttemptDrawer.propTypes = {
  envId: PropTypes.string.isRequired,
  // The Attempts row, kept while closing; its result shapes the skeleton.
  attempt: PropTypes.shape({
    id: PropTypes.string.isRequired,
    scenarioName: PropTypes.string,
    number: PropTypes.number,
    round: PropTypes.number,
    checkpoint: PropTypes.string,
    result: PropTypes.string,
  }),
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
};
