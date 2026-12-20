import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  Collapse,
} from "@mui/material";
import Iconify from "src/components/iconify";

import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../../workspace/workspace.constants";
import { CONSOLE_COPY } from "../build.constants";
import {
  isAdaptationApproval,
  isAdaptationYes,
} from "src/pages/dashboard/harness/harnessShared";
import AskUserQuestionCard from "./AskUserQuestionCard";
import { StepSpinner } from "./BuilderProgress";
import ChatMarkdown from "./ChatMarkdown";
import NudgeCard from "./NudgeCard";
import { groupTurnSteps, summarizeStepGroup } from "./stepGroups";

const MONO = "ui-monospace, Menlo, monospace";

// Module-local (not exported) so it can be shared by Step and Turn without
// tripping react-refresh/only-export-components.
const STEP_SHAPE = PropTypes.shape({
  id: PropTypes.string,
  kind: PropTypes.oneOf([
    "think",
    "note",
    "tool",
    "file",
    "json",
    "ask",
    "group",
    "activity",
    "error",
    "cancelled",
    "completed",
    "nudge-line",
    "node",
  ]),
  text: PropTypes.string,
  // kind "node": a card the chat carries as is.
  node: PropTypes.node,
  markdown: PropTypes.bool,
  label: PropTypes.string,
  result: PropTypes.string,
  state: PropTypes.oneOf(["running", "completed", "failed", "interrupted"]),
  stage: PropTypes.string,
  path: PropTypes.string,
  note: PropTypes.string,
  value: PropTypes.string,
  count: PropTypes.number,
  lines: PropTypes.arrayOf(PropTypes.string),
  logLines: PropTypes.arrayOf(PropTypes.string),
  logLineId: PropTypes.string,
  question: PropTypes.object,
  blockingInput: PropTypes.object,
  resolved: PropTypes.bool,
  answerText: PropTypes.string,
  // The server did not take the answer: the reason it serves.
  answerFailed: PropTypes.shape({ reason: PropTypes.string }),
  closed: PropTypes.shape({ reason: PropTypes.string }),
  onSubmit: PropTypes.func,
  onAnswer: PropTypes.func,
  onAnswerSecret: PropTypes.func,
  onStop: PropTypes.func,
  onSkip: PropTypes.func,
  onRetry: PropTypes.func,
});

/* ── one turn ────────────────────────────────────────────────────────────── */

export function Turn({ turn, onOpenLogs }) {
  const groupedItems = useMemo(
    () => groupTurnSteps(turn?.steps),
    [turn?.steps],
  );

  if (!turn) return null;

  if (turn.role === "user") {
    return (
      <Stack alignItems="flex-end" spacing={0.25} data-message-id={turn.id}>
        <Box
          sx={{
            maxWidth: "82%",
            px: 2,
            py: 1,
            borderRadius: "8px",
            bgcolor: "action.selected",
            // Waiting in the server's queue; the builder hasn't picked it up yet.
            opacity: turn.queued ? 0.6 : 1,
          }}
        >
          {/* pre-wrap keeps the line breaks the user typed. */}
          <Typography
            sx={{
              typography: "m3",
              color: "text.primary",
              whiteSpace: "pre-wrap",
            }}
          >
            {turn.text}
          </Typography>
        </Box>
        {turn.queued && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {CONSOLE_COPY.queued}
          </Typography>
        )}
      </Stack>
    );
  }

  if (turn.role === "system") return <NudgeCard turn={turn} />;

  return (
    <Stack spacing={1.5}>
      {turn.title && (
        <Typography
          sx={{
            typography: "s1",
            fontWeight: 500,
            color: "text.primary",
            pt: 0.5,
          }}
        >
          {turn.title}
        </Typography>
      )}
      {groupedItems.map((item, i) =>
        item.type === "group" ? (
          <ActivityStepGroup
            key={item.id}
            steps={item.steps}
            onOpenLogs={onOpenLogs}
          />
        ) : (
          <div
            key={item.step.id ?? i}
            data-message-id={item.step.id ?? undefined}
            data-answer-id={item.step.answerId}
          >
            <Step step={item.step} onOpenLogs={onOpenLogs} />
          </div>
        ),
      )}
      {turn.card && (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            px: 1.5,
            py: 1.25,
          }}
        >
          {/* The fix's outcome can carry the builder's own markdown. */}
          <ChatMarkdown text={turn.card.text} small />
          <ViewerLock
            locked={turn.card.locked}
            title={WORKSPACE_COPY.viewer.run}
          >
            <Button
              size="small"
              variant="contained"
              disabled={turn.card.locked}
              onClick={turn.card.onAction}
              sx={{ mt: 1 }}
            >
              {turn.card.action}
            </Button>
          </ViewerLock>
        </Box>
      )}
    </Stack>
  );
}
Turn.propTypes = {
  turn: PropTypes.shape({
    id: PropTypes.string,
    role: PropTypes.oneOf(["builder", "user", "system"]),
    title: PropTypes.string,
    text: PropTypes.string,
    steps: PropTypes.arrayOf(STEP_SHAPE),
    // A user line still waiting for the builder.
    queued: PropTypes.bool,
    // A short note with one button, e.g. how a fix ended.
    card: PropTypes.shape({
      text: PropTypes.string,
      action: PropTypes.string,
      locked: PropTypes.bool,
      onAction: PropTypes.func,
    }),
  }),
  onOpenLogs: PropTypes.func,
};

/* ── activity step group ─────────────────────────────────────────────────── */

function ActivityStepGroup({ steps, onOpenLogs }) {
  const [open, setOpen] = useState(false);
  const meta = useMemo(() => summarizeStepGroup(steps), [steps]);
  const isRunning = meta.status === "running";
  const isFailed = meta.status === "failed";

  return (
    <Box data-testid="activity-step-group" data-state={meta.status}>
      <Box
        sx={{
          borderRadius: "6px",
          border: "1px solid",
          borderColor: isFailed ? "status.danger.border" : "divider",
          bgcolor: isFailed ? "status.danger.bg" : "background.neutral",
        }}
      >
        <ButtonBase
          data-testid="step-group-toggle"
          aria-expanded={open}
          onClick={() => setOpen((prev) => !prev)}
          sx={{
            width: "100%",
            display: "flex",
            alignItems: "center",
            justifyContent: "flex-start",
            gap: 1,
            px: 1.25,
            py: 0.75,
            borderRadius: "6px",
            textAlign: "left",
            "&:hover": isFailed
              ? {
                  backgroundImage: (theme) =>
                    `linear-gradient(${theme.palette.action.hover}, ${theme.palette.action.hover})`,
                }
              : { bgcolor: "action.hover" },
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 1,
            },
          }}
        >
          {isRunning ? (
            <StepSpinner size={13} />
          ) : isFailed ? (
            <Iconify
              icon="solar:danger-circle-bold"
              width={14}
              sx={{ color: "status.danger.solid", flexShrink: 0 }}
            />
          ) : (
            <Iconify
              icon="solar:check-circle-linear"
              width={14}
              sx={{ color: "status.success.solid", flexShrink: 0 }}
            />
          )}
          <Typography
            noWrap
            sx={{
              typography: "s1",
              fontWeight: isFailed ? 500 : 400,
              color: isFailed ? "status.danger.fg" : "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {meta.summary}
          </Typography>
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={12}
            sx={{
              color: isFailed ? "status.danger.fg" : "text.secondary",
              flexShrink: 0,
            }}
          />
        </ButtonBase>
        {isFailed && !open && meta.failedDetail && (
          <Typography
            noWrap
            data-testid="step-group-failed-detail"
            sx={{
              typography: "s2",
              color: "status.danger.fg",
              pl: 4,
              pr: 1.25,
              pb: 0.75,
            }}
          >
            {meta.failedDetail}
          </Typography>
        )}
      </Box>
      <Collapse in={open} unmountOnExit>
        <Stack
          data-testid="step-group-list"
          spacing={0.5}
          sx={{
            ml: 1.5,
            mt: 0.75,
            pl: 1.5,
            borderLeft: "1px solid",
            borderColor: isFailed ? "status.danger.border" : "divider",
          }}
        >
          {steps.map((entry, idx) => (
            <Step
              key={entry.id ?? idx}
              step={entry}
              onOpenLogs={onOpenLogs}
            />
          ))}
        </Stack>
      </Collapse>
    </Box>
  );
}
ActivityStepGroup.propTypes = {
  steps: PropTypes.arrayOf(STEP_SHAPE).isRequired,
  onOpenLogs: PropTypes.func,
};

/* ── one step ────────────────────────────────────────────────────────────── */

// Status roles (theme.palette.status): running is info, completed success,
// failed danger.
const TOOL_ROLE = {
  running: "info",
  completed: "success",
  failed: "danger",
  // A tool that never finished because the run stopped — a muted, non-pulsing dot.
  interrupted: "neutral",
};

// Where an adaptation's approval stands: only a yes the builder took is an approval.
function approvalRow({ resolved, answerText, answerFailed }) {
  if (!resolved)
    return {
      role: "warning",
      text: "Waiting for your approval in Review the design",
    };
  const reply = answerText ? `: “${answerText}”` : "";
  if (answerFailed)
    return {
      role: "danger",
      text: [`Your reply wasn't taken${reply}`, answerFailed.reason]
        .filter(Boolean)
        .join(". "),
    };
  if (isAdaptationYes(answerText))
    return { role: "success", text: "Approved in Review the design" };
  return { role: "neutral", text: `You replied${reply}` };
}

export function Step({ step, onOpenLogs }) {
  const [open, setOpen] = useState(false);

  if (!step) return null;

  if (step.kind === "think" || step.kind === "note") {
    if (step.markdown) {
      return <ChatMarkdown text={step.text} dim={step.kind === "think"} />;
    }
    return (
      <Typography
        sx={{
          typography: "m3",
          color: step.kind === "think" ? "text.secondary" : "text.primary",
        }}
      >
        {step.text}
      </Typography>
    );
  }

  if (step.kind === "node") return step.node;

  if (step.kind === "ask" && isAdaptationApproval(step.question)) {
    // An adaptation's design is approved on Review the design, not answered here.
    const { role, text } = approvalRow(step);
    return (
      <QuietRow role={role}>
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {text}
        </Typography>
      </QuietRow>
    );
  }

  if (step.kind === "ask") {
    return (
      <AskUserQuestionCard
        question={step.question}
        blockingInput={step.blockingInput}
        onSubmit={step.onSubmit}
        onAnswer={step.onAnswer}
        onAnswerSecret={step.onAnswerSecret}
        onStop={step.onStop}
        onSkip={step.onSkip}
        resolved={step.resolved}
        answerText={step.answerText}
        answerFailed={step.answerFailed}
        closed={step.closed}
      />
    );
  }

  if (step.kind === "file") {
    return <FileStep step={step} onOpenLogs={onOpenLogs} />;
  }

  if (step.kind === "activity") {
    return <ActivityLineStep step={step} onOpenLogs={onOpenLogs} />;
  }

  if (step.kind === "json") {
    return (
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          onClick={() => setOpen((o) => !o)}
          sx={{
            py: 0.5,
            cursor: "pointer",
            borderRadius: "4px",
            px: 1,
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={12}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography
            sx={{ typography: "s1", fontFamily: MONO, color: "text.secondary" }}
          >
            {step.label}
          </Typography>
        </Stack>
        <Collapse in={open} unmountOnExit>
          <Typography
            sx={{
              ml: 3,
              mt: 0.5,
              px: 1.5,
              py: 1,
              borderRadius: "4px",
              typography: "s1",
              color: "text.secondary",
              whiteSpace: "pre-wrap",
              fontFamily: MONO,
              bgcolor: "background.neutral",
            }}
          >
            {step.value}
          </Typography>
          <StepLogDetails
            logLines={step.logLines}
            logLineId={step.logLineId}
            onOpenLogs={onOpenLogs}
          />
        </Collapse>
      </Box>
    );
  }

  // "Run activity · N updates" — a collapsible fold of consecutive reading/stage
  // events, so the tool chatter stays quiet until the reader opens it.
  if (step.kind === "group") {
    return (
      <Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          onClick={() => setOpen((o) => !o)}
          sx={{
            py: 0.5,
            cursor: "pointer",
            borderRadius: "4px",
            px: 1,
            "&:hover": { bgcolor: "action.hover" },
          }}
        >
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={12}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            Run activity · {step.count} update{step.count === 1 ? "" : "s"}
          </Typography>
        </Stack>
        <Collapse in={open} unmountOnExit>
          <Stack spacing={0.25} sx={{ ml: 3, mt: 0.5 }}>
            {(step.lines || []).map((line, i) => (
              <Typography
                key={i}
                sx={{
                  typography: "s1",
                  color: "text.secondary",
                  fontFamily: MONO,
                }}
              >
                {line}
              </Typography>
            ))}
          </Stack>
        </Collapse>
      </Box>
    );
  }

  if (step.kind === "error") {
    return (
      <QuietRow role="danger">
        <Typography
          sx={{ typography: "s1", color: "text.primary", flex: 1, minWidth: 0 }}
        >
          {step.text}
        </Typography>
        {step.onRetry && (
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            onClick={step.onRetry}
            sx={{ flexShrink: 0 }}
          >
            Retry
          </Button>
        )}
      </QuietRow>
    );
  }

  if (step.kind === "cancelled") {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 0.5, py: 0.25 }}
      >
        <Iconify
          icon="solar:close-circle-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {step.text || "Stopped."}
        </Typography>
      </Stack>
    );
  }

  if (step.kind === "completed") {
    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 0.5, py: 0.25 }}
      >
        <Iconify
          icon="solar:check-circle-bold"
          width={14}
          sx={{ color: "status.success.solid", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {step.text || "Done."}
        </Typography>
      </Stack>
    );
  }

  if (step.kind === "nudge-line") {
    return (
      <Typography
        sx={{ typography: "s1", color: "text.secondary", px: 0.5, py: 0.25 }}
      >
        {step.text}
      </Typography>
    );
  }

  return <ToolStep step={step} onOpenLogs={onOpenLogs} />;
}
Step.propTypes = {
  step: STEP_SHAPE,
  onOpenLogs: PropTypes.func,
};

function StepLogDetails({ logLines, logLineId, onOpenLogs }) {
  const hasLines = Array.isArray(logLines) && logLines.length > 0;
  const canOpenLogs = Boolean(onOpenLogs && (logLineId || hasLines));
  if (!hasLines && !canOpenLogs) return null;

  return (
    <Box
      sx={{
        ml: 3,
        mt: 0.5,
        mb: 0.5,
        px: 1.5,
        py: 1,
        borderRadius: "4px",
        bgcolor: "background.neutral",
        border: "1px solid",
        borderColor: "divider",
      }}
    >
      {hasLines && (
        <Typography
          data-testid="tool-step-logs"
          sx={{
            typography: "s1",
            fontFamily: MONO,
            color: "text.secondary",
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
            maxHeight: 240,
            overflowY: "auto",
          }}
        >
          {logLines.join("\n")}
        </Typography>
      )}
      {canOpenLogs && (
        <ButtonBase
          data-testid="step-open-sandbox-logs"
          onClick={() => onOpenLogs(logLineId ?? null)}
          sx={{
            mt: hasLines ? 0.75 : 0,
            display: "inline-flex",
            alignItems: "center",
            gap: 0.5,
            borderRadius: "4px",
            px: 0.5,
            py: 0.25,
            color: "text.link",
            "&:hover": { bgcolor: "action.hover" },
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 1,
            },
          }}
        >
          <Iconify icon="solar:document-text-linear" width={13} />
          <Typography sx={{ typography: "s2", color: "inherit" }}>
            Open sandbox logs
          </Typography>
        </ButtonBase>
      )}
    </Box>
  );
}
StepLogDetails.propTypes = {
  logLines: PropTypes.arrayOf(PropTypes.string),
  logLineId: PropTypes.string,
  onOpenLogs: PropTypes.func,
};

function FileStep({ step, onOpenLogs }) {
  const [open, setOpen] = useState(false);
  const role = TOOL_ROLE[step.state] || "success";
  const hasLogs = Array.isArray(step.logLines) && step.logLines.length > 0;
  const expandable = Boolean(
    hasLogs || (onOpenLogs && step.logLineId),
  );

  const row = (
    <QuietRow role={role}>
      <Typography
        sx={{
          typography: "s1",
          fontFamily: MONO,
          flexShrink: 0,
          maxWidth: "60%",
          color: "text.primary",
        }}
      >
        {step.path}
      </Typography>
      <Typography
        noWrap
        sx={{
          typography: "s1",
          color: "text.secondary",
          flex: 1,
          minWidth: 0,
        }}
      >
        {step.note}
      </Typography>
      {expandable && (
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={12}
          sx={{ flexShrink: 0, color: "text.secondary" }}
        />
      )}
    </QuietRow>
  );

  if (!expandable) return row;

  const toggle = () => setOpen((prev) => !prev);
  return (
    <Box>
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        aria-label={step.path}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        }}
        sx={{
          cursor: "pointer",
          borderRadius: "4px",
          outline: "none",
          "&:hover, &:focus-visible": { bgcolor: "action.hover" },
        }}
      >
        {row}
      </Box>
      <Collapse in={open} unmountOnExit>
        <StepLogDetails
          logLines={step.logLines}
          logLineId={step.logLineId}
          onOpenLogs={onOpenLogs}
        />
      </Collapse>
    </Box>
  );
}
FileStep.propTypes = {
  step: STEP_SHAPE,
  onOpenLogs: PropTypes.func,
};

function ActivityLineStep({ step, onOpenLogs }) {
  const [open, setOpen] = useState(false);
  const role = step.state === "failed" ? "danger" : "neutral";
  const hasLogs = Array.isArray(step.logLines) && step.logLines.length > 0;
  const expandable = Boolean(
    step.result || hasLogs || (onOpenLogs && step.logLineId),
  );

  const row = (
    <QuietRow role={role}>
      <Typography
        sx={{
          typography: "s1",
          color: step.state === "failed" ? "status.danger.fg" : "text.secondary",
          fontFamily: MONO,
          flex: 1,
          minWidth: 0,
        }}
      >
        {step.text}
      </Typography>
      {expandable && (
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={12}
          sx={{ flexShrink: 0, color: "text.secondary" }}
        />
      )}
    </QuietRow>
  );

  if (!expandable) return row;

  const toggle = () => setOpen((prev) => !prev);
  return (
    <Box>
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        aria-label={step.text}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        }}
        sx={{
          cursor: "pointer",
          borderRadius: "4px",
          outline: "none",
          "&:hover, &:focus-visible": { bgcolor: "action.hover" },
        }}
      >
        {row}
      </Box>
      <Collapse in={open} unmountOnExit>
        {step.result && (
          <Typography
            data-testid="tool-step-output"
            sx={{
              ml: 3,
              mt: 0.5,
              mb: 0.5,
              px: 1.5,
              py: 1,
              borderRadius: "4px",
              typography: "s1",
              fontFamily: MONO,
              color: "text.secondary",
              whiteSpace: "pre-wrap",
              overflowWrap: "anywhere",
              maxHeight: 320,
              overflowY: "auto",
              bgcolor: "background.neutral",
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            {step.result}
          </Typography>
        )}
        <StepLogDetails
          logLines={step.logLines}
          logLineId={step.logLineId}
          onOpenLogs={onOpenLogs}
        />
      </Collapse>
    </Box>
  );
}
ActivityLineStep.propTypes = {
  step: STEP_SHAPE,
  onOpenLogs: PropTypes.func,
};

// Pretty-print a tool result that is JSON; anything else is shown as written.
function formatToolOutput(text) {
  try {
    const parsed = JSON.parse(text);
    return parsed !== null && typeof parsed === "object"
      ? JSON.stringify(parsed, null, 2)
      : text;
  } catch {
    return text;
  }
}

// A tool call — a quiet reading row that goes amber while running, green on
// success, red on failure; the running dot pulses. Like Claude's tool rows, a
// finished call is collapsed to a one-line preview and opens to its full output
// on click (or Enter/Space). There are no inputs to show: the conversation
// events carry only the tool name and its result.
function ToolStep({ step, onOpenLogs }) {
  const [open, setOpen] = useState(false);
  const role = TOOL_ROLE[step.state] || "success";
  const running = step.state === "running";
  const hasLogs = Array.isArray(step.logLines) && step.logLines.length > 0;
  const hasOpenLogs = Boolean(onOpenLogs && step.logLineId);
  const hasResult = Boolean(step.result);
  const expandable = !running && (hasResult || hasLogs || hasOpenLogs);
  // Formatted once per result: every turn re-renders on each keystroke and poll.
  const output = useMemo(
    () => (hasResult && !running ? formatToolOutput(step.result) : null),
    [hasResult, running, step.result],
  );

  const row = (
    <QuietRow role={role} pulse={running}>
      <Typography
        sx={{
          typography: "s1",
          fontFamily: MONO,
          flexShrink: 0,
          maxWidth: "60%",
          color: "text.primary",
        }}
      >
        {step.label}
      </Typography>
      <Typography
        noWrap
        sx={{ typography: "s1", color: "text.secondary", flex: 1, minWidth: 0 }}
      >
        {running ? "…" : step.result}
      </Typography>
      {expandable && (
        <Iconify
          className="tool-step-chevron"
          icon="solar:alt-arrow-down-linear"
          width={12}
          sx={{
            flexShrink: 0,
            color: "text.secondary",
            opacity: open ? 1 : 0,
            transform: open ? "rotate(180deg)" : "none",
            transition: (t) =>
              t.transitions.create(["opacity", "transform"], {
                duration: t.transitions.duration.shorter,
              }),
          }}
        />
      )}
    </QuietRow>
  );

  if (!expandable) return row;

  const toggle = () => setOpen((o) => !o);
  return (
    <Box>
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        // Named by the tool alone; otherwise the whole result preview becomes
        // the button's name.
        aria-label={step.label}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        }}
        sx={{
          cursor: "pointer",
          borderRadius: "4px",
          outline: "none",
          "&:hover, &:focus-visible": { bgcolor: "action.hover" },
          "&:hover .tool-step-chevron, &:focus-visible .tool-step-chevron": {
            opacity: 1,
          },
        }}
      >
        {row}
      </Box>
      <Collapse in={open} unmountOnExit>
        {output !== null && (
          <Typography
            data-testid="tool-step-output"
            sx={{
              ml: 3,
              mt: 0.5,
              mb: 0.5,
              px: 1.5,
              py: 1,
              borderRadius: "4px",
              typography: "s1",
              fontFamily: MONO,
              color: "text.secondary",
              whiteSpace: "pre-wrap",
              overflowWrap: "anywhere",
              maxHeight: 320,
              overflowY: "auto",
              bgcolor: "background.neutral",
              border: "1px solid",
              borderColor: "divider",
            }}
          >
            {output}
          </Typography>
        )}
        <StepLogDetails
          logLines={step.logLines}
          logLineId={step.logLineId}
          onOpenLogs={onOpenLogs}
        />
      </Collapse>
    </Box>
  );
}
ToolStep.propTypes = {
  step: STEP_SHAPE,
  onOpenLogs: PropTypes.func,
};

/* ── step-row primitive ──────────────────────────────────────────────────── */

// A status dot on the left, whatever the caller passes on the right. No
// background fill, no border — repeated in a row it reads as a list of results,
// not a stack of chips. `role` is a status role (theme.palette.status);
// `pulse` animates the dot for an in-flight tool call.
export function QuietRow({ role, pulse, children }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      sx={{ px: 0.5, py: 0.25 }}
    >
      <Box
        sx={{
          width: 8,
          height: 8,
          borderRadius: "50%",
          flexShrink: 0,
          bgcolor: `status.${role}.solid`,
          ...(pulse && {
            animation: "quietPulse 1.1s ease-in-out infinite",
            "@keyframes quietPulse": {
              "0%,100%": { opacity: 0.35 },
              "50%": { opacity: 1 },
            },
            "@media (prefers-reduced-motion: reduce)": { animation: "none" },
          }),
        }}
      />
      {children}
    </Stack>
  );
}
QuietRow.propTypes = {
  role: PropTypes.oneOf([
    "success",
    "warning",
    "danger",
    "info",
    "neutral",
    "discovery",
  ]),
  pulse: PropTypes.bool,
  children: PropTypes.node,
};
