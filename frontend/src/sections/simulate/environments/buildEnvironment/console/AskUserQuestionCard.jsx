import PropTypes from "prop-types";
import { useId, useRef, useState } from "react";
import {
  Box,
  Stack,
  Typography,
  Button,
  TextField,
  Checkbox,
  Radio,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { isTrustedBuildQuestionPayload } from "src/api/simulate-environments/conversationProjection";

import BuildQuestionCard from "./BuildQuestionCard";
import ChatMarkdown from "./ChatMarkdown";

// Prompts are the model's free text. Plain questions must show exactly as written,
// so one stray signal like `# of rooms` or a single `code` span is not enough: it
// takes two, or a table's `|---|---|` row (not just any line with a pipe in it).
const MARKDOWN_SIGNAL =
  /^(#{1,6} |[-*+] |\d+[.)] |> |```)|\*\*[^*\s][^*]*\*\*|`[^`\n]+`/gm;
const TABLE_DIVIDER = /^\s*\|?\s*:?-+:?\s*\|[\s|:-]*$/m;
const looksLikeMarkdown = (text = "") =>
  TABLE_DIVIDER.test(text) || (text.match(MARKDOWN_SIGNAL) || []).length >= 2;

function Prompt({ text, sx }) {
  if (looksLikeMarkdown(text)) {
    // The opening line reads as the question; anything after it, like a full
    // design to approve, stays regular weight.
    return (
      <ChatMarkdown
        text={text}
        sx={{
          typography: "s1",
          "& > p:first-of-type": { fontWeight: 500 },
          ...sx,
        }}
      />
    );
  }
  return (
    <Typography
      sx={{
        typography: "s1",
        fontWeight: 500,
        whiteSpace: "pre-wrap",
        color: "text.primary",
        ...sx,
      }}
    >
      {text}
    </Typography>
  );
}
Prompt.propTypes = { text: PropTypes.string, sx: PropTypes.object };

/**
 * Claude-style AskUserQuestion card, ported for use inside the
 * workspace chat when the builder is in Guided mode.
 *
 * State-managed internally — the caller passes a `question` and an
 * `onSubmit(answer)` callback, everything in between (single/multi
 * select, "Other" free text, Skip, Submit gating) is handled here.
 *
 * question:
 *   {
 *     step: 1, total: 3,
 *     prompt: "How should refunds above $200 behave?",
 *     multiSelect: false,
 *     options: [
 *       { label: "Require supervisor approval", description: "..." },
 *       { label: "Auto-approve up to $500", description: "..." },
 *     ],
 *   }
 *
 * onSubmit(answers) — chosen labels (+ any "Other" text)
 */
export default function AskUserQuestionCard({
  question,
  blockingInput,
  onSubmit,
  onAnswer,
  onAnswerSecret,
  onStop,
  onSkip,
  resolved: resolvedProp = false,
  answerText,
  answerFailed,
  closed,
}) {
  const buildQuestion = isTrustedBuildQuestionPayload(blockingInput)
    ? blockingInput
    : isTrustedBuildQuestionPayload(question)
      ? question
      : null;

  if (buildQuestion) {
    if (closed && !resolvedProp) {
      return (
        <ClosedSummary
          question={{
            prompt: buildQuestion.title || buildQuestion.subject || "",
          }}
          reason={closed.reason}
        />
      );
    }
    if (resolvedProp) {
      return (
        <ResolvedSummary
          question={{
            prompt: buildQuestion.title || buildQuestion.subject || "",
            options: [],
          }}
          answer={{ external: true }}
          text={answerText}
          failed={answerFailed}
        />
      );
    }
    return (
      <BuildQuestionCard
        question={buildQuestion}
        onAnswer={
          onAnswer ||
          ((value) => onSubmit?.(Array.isArray(value) ? value : [value]))
        }
        onAnswerSecret={
          onAnswerSecret ||
          (() => Promise.reject(new Error("Secret submission is unavailable.")))
        }
        onStop={onStop || (() => {})}
      />
    );
  }

  return (
    <GuidedQuestionCard
      question={question}
      onSubmit={onSubmit}
      onSkip={onSkip}
      resolved={resolvedProp}
      answerText={answerText}
      answerFailed={answerFailed}
      closed={closed}
    />
  );
}

function GuidedQuestionCard({
  question,
  onSubmit,
  onSkip,
  resolved: resolvedProp = false,
  answerText,
  answerFailed,
  closed,
}) {
  const groupName = useId();
  const [answer, setAnswer] = useState({ pick: null, picks: [], other: "" });
  const [resolved, setResolved] = useState(null);
  const otherInput = useRef(null);

  const otherIndex = question.options.length;
  const otherActive = answer.other.trim().length > 0;

  const rowIsSelected = (i) => {
    if (i === otherIndex) return otherActive;
    if (question.multiSelect) return answer.picks.includes(i);
    return answer.pick === i;
  };

  const canSubmit = question.multiSelect
    ? answer.picks.length > 0 || otherActive
    : answer.pick != null || otherActive;

  const pick = (i) => {
    if (i === otherIndex) return;
    if (question.multiSelect) {
      setAnswer((a) => {
        const has = a.picks.includes(i);
        return {
          ...a,
          picks: has ? a.picks.filter((v) => v !== i) : [...a.picks, i],
        };
      });
    } else {
      // One choice: picking an option clears a typed answer.
      setAnswer((a) => ({ ...a, pick: i, other: "" }));
    }
  };

  const chosenLabels = () => {
    const labels = question.multiSelect
      ? answer.picks.map((i) => question.options[i]?.label).filter(Boolean)
      : answer.pick != null
        ? [question.options[answer.pick]?.label].filter(Boolean)
        : [];
    const other = answer.other.trim();
    return other ? [...labels, other] : labels;
  };

  const submit = () => {
    setResolved({ ...answer });
    onSubmit?.(chosenLabels());
  };
  const skip = () => {
    setResolved({ skipped: true });
    onSkip?.();
  };

  // Resolved either by this session's submit (internal state) or because the
  // conversation came back already answered (props) — e.g. after a page refresh.
  if (closed && !resolved && !resolvedProp) {
    return <ClosedSummary question={question} reason={closed.reason} />;
  }

  if (resolved || resolvedProp) {
    return (
      <ResolvedSummary
        question={question}
        answer={resolved || { external: true }}
        text={resolved ? undefined : answerText}
        // What the server made of the answer, given just now or before a reload: a failed one never keeps the check.
        failed={answerFailed}
      />
    );
  }

  return (
    <Box
      sx={{
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      {/* header */}
      <Stack
        direction="row"
        alignItems="flex-start"
        spacing={1}
        sx={{ px: 2, py: 1.5 }}
      >
        <Box
          sx={{
            px: 0.75,
            py: 0.25,
            borderRadius: "4px",
            flexShrink: 0,
            bgcolor: "action.selected",
            color: "text.secondary",
            typography: "s3",
            fontWeight: 500,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {question.step}/{question.total}
        </Box>
        <Prompt text={question.prompt} sx={{ flex: 1, minWidth: 0 }} />
      </Stack>

      {/* options */}
      <Stack
        spacing={0.75}
        role={question.multiSelect ? "group" : "radiogroup"}
        aria-label={question.prompt}
        sx={{ px: 1.5, pb: 1 }}
      >
        {question.options.map((opt, i) => (
          <AskOptionRow
            key={opt.label}
            label={opt.label}
            description={opt.description}
            selected={rowIsSelected(i)}
            multi={question.multiSelect}
            onSelect={() => pick(i)}
            groupName={groupName}
          />
        ))}
        {!question.optionsOnly && (
          <AskOptionRow
            label="Other"
            selected={otherActive}
            multi={question.multiSelect}
            // Picked by typing: the row hands focus to its text box.
            onSelect={() => otherInput.current?.focus()}
            bottomChildren={
              <TextField
                size="small"
                fullWidth
                variant="outlined"
                value={answer.other}
                onChange={(e) => {
                  const other = e.target.value;
                  // One choice: typing an answer clears the picked option.
                  setAnswer((a) => ({
                    ...a,
                    other,
                    pick: question.multiSelect || !other.trim() ? a.pick : null,
                  }));
                }}
                placeholder="Type your own answer here"
                inputRef={otherInput}
                inputProps={{ "aria-label": "Other answer" }}
                InputProps={{
                  sx: {
                    typography: "m3",
                    bgcolor: "background.paper",
                  },
                }}
                sx={{ mt: 0.75 }}
              />
            }
          />
        )}
      </Stack>

      {/* bottom bar */}
      <Stack direction="row" alignItems="center" sx={{ px: 2, py: 1.5 }}>
        <Box flex={1} />
        <Stack direction="row" spacing={1}>
          {onSkip && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={skip}
            >
              Skip
            </Button>
          )}
          <Button
            size="small"
            variant="contained"
            onClick={submit}
            disabled={!canSubmit}
          >
            Submit
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}
AskUserQuestionCard.propTypes = {
  question: PropTypes.object,
  blockingInput: PropTypes.object,
  onSubmit: PropTypes.func,
  onAnswer: PropTypes.func,
  onAnswerSecret: PropTypes.func,
  onStop: PropTypes.func,
  onSkip: PropTypes.func,
  // When the conversation returns an already-answered question, the card renders
  // its resolved summary from these props instead of internal submit state.
  resolved: PropTypes.bool,
  answerText: PropTypes.string,
  // The server did not take the answer: shown failed with its reason.
  answerFailed: PropTypes.shape({ reason: PropTypes.string }),
  closed: PropTypes.shape({ reason: PropTypes.string }),
};
GuidedQuestionCard.propTypes = {
  question: PropTypes.object.isRequired,
  onSubmit: PropTypes.func,
  onSkip: PropTypes.func,
  resolved: PropTypes.bool,
  answerText: PropTypes.string,
  answerFailed: PropTypes.shape({ reason: PropTypes.string }),
  closed: PropTypes.shape({ reason: PropTypes.string }),
};

function ClosedSummary({ question, reason }) {
  return (
    <Box
      data-testid="question-closed"
      sx={{
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        px: 2,
        py: 1.5,
      }}
    >
      <Prompt text={question.prompt} />
      <Stack
        direction="row"
        alignItems="flex-start"
        spacing={0.75}
        sx={{ mt: 0.75 }}
      >
        <Iconify
          icon="solar:clock-circle-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0, mt: "2px" }}
        />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {reason}
        </Typography>
      </Stack>
    </Box>
  );
}
ClosedSummary.propTypes = {
  question: PropTypes.object.isRequired,
  reason: PropTypes.string,
};

function AskOptionRow({
  label,
  description,
  selected,
  multi,
  onSelect,
  bottomChildren,
  groupName,
}) {
  const descriptionId = useId();
  return (
    // The row is the control: it takes the click, the keys and the checked state.
    <Box
      role={multi ? "checkbox" : "radio"}
      aria-label={label}
      aria-describedby={description ? descriptionId : undefined}
      aria-checked={Boolean(selected)}
      tabIndex={0}
      onClick={(event) => {
        if (bottomChildren && event.target.closest("input")) return;
        onSelect();
      }}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === " " || event.key === "Enter") {
          event.preventDefault();
          onSelect();
        }
      }}
      sx={{
        p: 1.5,
        borderRadius: "8px",
        cursor: "pointer",
        border: "1px solid",
        borderColor: selected ? "text.primary" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        "&:hover": { bgcolor: selected ? "action.selected" : "action.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "text.primary",
          outlineOffset: 2,
        },
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={1.25}>
        {multi ? (
          <Checkbox
            checked={Boolean(selected)}
            tabIndex={-1}
            size="small"
            onChange={() => {}}
            inputProps={{ "aria-hidden": true }}
            sx={{ p: 0, mt: "1px", flexShrink: 0, pointerEvents: "none" }}
          />
        ) : (
          <Radio
            checked={Boolean(selected)}
            tabIndex={-1}
            size="small"
            name={groupName}
            onChange={() => {}}
            inputProps={{ "aria-hidden": true }}
            sx={{ p: 0, mt: "1px", flexShrink: 0, pointerEvents: "none" }}
          />
        )}
        <Box flex={1} minWidth={0}>
          <Typography
            sx={{
              typography: "s1",
              fontWeight: selected ? 500 : 400,
              color: "text.primary",
            }}
          >
            {label}
          </Typography>
          {description && (
            <Typography
              id={descriptionId}
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {description}
            </Typography>
          )}
        </Box>
      </Stack>
      {bottomChildren}
    </Box>
  );
}
AskOptionRow.propTypes = {
  label: PropTypes.string,
  description: PropTypes.string,
  selected: PropTypes.bool,
  multi: PropTypes.bool,
  onSelect: PropTypes.func,
  bottomChildren: PropTypes.node,
  groupName: PropTypes.string,
};

/**
 * Compact summary shown after the user submits — mirrors Claude's
 * post-submit shape: prompt on top, chosen option(s) below with a
 * dimmed check icon, and a subtle divider.
 */
function ResolvedSummary({ question, answer, text, failed }) {
  const picks = answer.skipped
    ? []
    : question.multiSelect
      ? (answer.picks || [])
          .map((i) => question.options[i]?.label)
          .filter(Boolean)
      : answer.pick != null
        ? [question.options[answer.pick]?.label].filter(Boolean)
        : [];
  const other = answer.other?.trim();
  // An externally-resolved question (from a refreshed conversation) carries only
  // the answer text — show it verbatim rather than reconstructing picks.
  const summary =
    text != null
      ? text
      : answer.skipped
        ? "Skipped"
        : other && picks.length === 0
          ? other
          : [...picks, other].filter(Boolean).join(" · ");

  return (
    <Box
      sx={{
        borderRadius: "8px",
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
        px: 2,
        py: 1.5,
      }}
    >
      <Prompt text={question.prompt} />
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ mt: 0.75 }}
        data-testid={failed ? "answer-not-taken" : "answer-taken"}
      >
        <Iconify
          icon={
            failed
              ? "solar:close-circle-bold"
              : answer.skipped
                ? "solar:close-circle-linear"
                : "solar:check-circle-bold"
          }
          width={14}
          sx={{
            color: failed
              ? "error.main"
              : answer.skipped
                ? "text.secondary"
                : "status.success.solid",
            flexShrink: 0,
          }}
        />
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          {summary}
        </Typography>
      </Stack>
      {failed?.reason ? (
        <Typography sx={{ typography: "s2", color: "error.main", mt: 0.5 }}>
          {failed.reason}
        </Typography>
      ) : null}
    </Box>
  );
}
ResolvedSummary.propTypes = {
  question: PropTypes.object,
  answer: PropTypes.object,
  text: PropTypes.string,
  failed: PropTypes.shape({ reason: PropTypes.string }),
};
