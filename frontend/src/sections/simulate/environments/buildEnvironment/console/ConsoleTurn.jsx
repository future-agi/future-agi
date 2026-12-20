import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Box,
  Button,
  CircularProgress,
  Collapse,
  Stack,
  Typography,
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
import ChatMarkdown from "./ChatMarkdown";
import NudgeCard from "./NudgeCard";

const MONO = "ui-monospace, Menlo, monospace";

// Module-local (not exported) so it can be shared by Step and Turn without
// tripping react-refresh/only-export-components.
const STEP_SHAPE = PropTypes.shape({
  kind: PropTypes.oneOf([
    "think",
    "note",
    "tool",
    "file",
    "json",
    "ask",
    "group",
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
  path: PropTypes.string,
  note: PropTypes.string,
  value: PropTypes.string,
  count: PropTypes.number,
  lines: PropTypes.arrayOf(PropTypes.string),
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

const ACTIVITY_KINDS = new Set(["tool", "file", "json", "group"]);

function stepDisplayLabel(step) {
  if (!step) return "";
  if (step.label) return step.label;
  if (step.path) return step.path;
  if (step.kind === "group") {
    return `${step.count ?? (step.lines || []).length} updates`;
  }
  return "";
}

/**
 * Fold consecutive build activity steps (tool calls, file writes, json, run
 * activity groups) between assistant messages / questions into a single
 * collapsible step group. Single standalone steps, assistant messages,
 * questions, and terminal rows stay ungrouped and always visible.
 */
function groupActivitySteps(steps = []) {
  const result = [];
  let buffer = [];

  const flush = () => {
    if (buffer.length === 0) return;
    if (buffer.length === 1) {
      result.push(buffer[0]);
    } else {
      result.push({
        id: `step-group-${buffer[0].id ?? result.length}`,
        kind: "step-group",
        steps: buffer,
      });
    }
    buffer = [];
  };

  for (const step of steps) {
    if (step && ACTIVITY_KINDS.has(step.kind)) {
      buffer.push(step);
    } else {
      flush();
      if (step) result.push(step);
    }
  }
  flush();
  return result;
}

function ActivityStepGroup({ group }) {
  const [open, setOpen] = useState(false);
  const items = group.steps || [];
  const runningStep = [...items]
    .reverse()
    .find((s) => s.state === "running");
  const failedSteps = items.filter((s) => s.state === "failed");
  const isRunning = Boolean(runningStep);
  const hasFailed = failedSteps.length > 0;
  const role = hasFailed ? "danger" : isRunning ? "info" : "success";

  const activeLabel = runningStep
    ? stepDisplayLabel(runningStep)
    : hasFailed
      ? stepDisplayLabel(failedSteps[0])
      : stepDisplayLabel(items[items.length - 1]);

  const summary = isRunning
    ? `Running ${items.length} steps${activeLabel ? ` · ${activeLabel}` : ""}`
    : hasFailed
      ? `Ran ${items.length} steps · ${failedSteps.length} failed${activeLabel ? ` (${activeLabel})` : ""}`
      : `Ran ${items.length} steps${activeLabel ? ` · ${activeLabel}` : ""}`;

  const toggle = () => setOpen((o) => !o);

  return (
    <Box data-testid="activity-step-group">
      <Box
        role="button"
        tabIndex={0}
        aria-expanded={open}
        aria-label={summary}
        onClick={toggle}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            toggle();
          }
        }}
        sx={{
          cursor: "pointer",
          borderRadius: 0.5,
          outline: "none",
          "&:hover, &:focus-visible": { bgcolor: "action.hover" },
        }}
      >
        <QuietRow role={role} pulse={isRunning}>
          {isRunning && (
            <CircularProgress
              size={12}
              thickness={5}
              sx={{ color: "status.info.fg", flexShrink: 0 }}
            />
          )}
          <Typography
            noWrap
            sx={{
              typography: "s1",
              color: hasFailed ? "status.danger.fg" : "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            {summary}
          </Typography>
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={12}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        </QuietRow>
      </Box>
      <Collapse in={open} unmountOnExit>
        <Stack
          spacing={0.5}
          sx={{
            ml: 2,
            mt: 0.5,
            pl: 1.5,
            borderLeft: "1px solid",
            borderColor: "divider",
          }}
        >
          {items.map((child, idx) => (
            <div
              key={child.id ?? idx}
              data-message-id={child.id ?? undefined}
              data-answer-id={child.answerId}
            >
              <Step step={child} />
            </div>
          ))}
        </Stack>
      </Collapse>
    </Box>
  );
}
ActivityStepGroup.propTypes = {
  group: PropTypes.shape({
    id: PropTypes.string,
    kind: PropTypes.oneOf(["step-group"]),
    steps: PropTypes.arrayOf(STEP_SHAPE),
  }).isRequired,
};

/* ── one turn ────────────────────────────────────────────────────────────── */

export function Turn({ turn }) {
  const groupedSteps = useMemo(
    () => groupActivitySteps(turn?.steps || []),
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
      {groupedSteps.map((step, i) =>
        step.kind === "step-group" ? (
          <ActivityStepGroup key={step.id ?? i} group={step} />
        ) : (
          <div
            key={step.id ?? i}
            data-message-id={step.id ?? undefined}
            data-answer-id={step.answerId}
          >
            <Step step={step} />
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

export function Step({ step }) {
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
    return (
      <QuietRow role="success">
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
      </QuietRow>
    );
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

  return <ToolStep step={step} />;
}
Step.propTypes = { step: STEP_SHAPE };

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
function ToolStep({ step }) {
  const [open, setOpen] = useState(false);
  const role = TOOL_ROLE[step.state] || "success";
  const running = step.state === "running";
  const expandable = !running && !!step.result;
  // Formatted once per result: every turn re-renders on each keystroke and poll.
  const output = useMemo(
    () => (expandable ? formatToolOutput(step.result) : null),
    [expandable, step.result],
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
      </Collapse>
    </Box>
  );
}
ToolStep.propTypes = { step: STEP_SHAPE };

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
