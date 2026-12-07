import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Chip,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import QuestionEditor from "src/sections/projects/LLMTracing/InstantEval/QuestionEditor";
import { EXAMPLES } from "src/sections/projects/LLMTracing/InstantEval/page/askExamples";
import {
  ANSWER_TYPES,
  cleanCategories,
  cleanDefinitions,
  validateInstantEval,
} from "src/sections/projects/LLMTracing/InstantEval/instantEvalPayloads";
import {
  MAX_ASK_ANSWERS,
  MAX_ASK_CALLS,
  MAX_ASK_CATEGORIES,
  MAX_ASK_QUESTIONS,
  askBody,
} from "src/api/simulate-environments/runAsks";

import AskFooter, { AskFailure, AskRefusal } from "./AskFooter";
import { READS, SCOPES, SELECTED_SCOPE, readsOfKinds } from "./askModel";
import { DOCS_HREF } from "./resultStatus";
import ScopePicker, { FieldLabel, ScopeReview } from "./ScopePicker";
import useAskCheck from "./useAskCheck";

/*
  Ask about this run's saved trials: Observe's Instant eval question editor,
  pointed at one run. Nothing runs until Evaluate. Each change is checked
  (what can be read, and the price) without writing anything, and Evaluate
  launches exactly what that check showed.
*/

// Refusals that mean what the person saw is out of date: check again.
const STALE = new Set(["selection_changed", "cost_changed"]);
// Conversation-level questions, as Observe offers for sessions.
const TRY_ONE = EXAMPLES.sessions;

let lastQuestionId = 0;
const blank = (seed = {}) => ({
  id: `question-${(lastQuestionId += 1)}`,
  question: seed.question || "",
  answerType: seed.answerType || ANSWER_TYPES.YES_NO,
  categories: (seed.categories || []).slice(0, MAX_ASK_CATEGORIES),
  definitions: seed.definitions || {},
});

const typed = (one) => !!one.question.trim();
const errorOf = (one) =>
  typed(one) ? validateInstantEval(one, "trial") : null;

/** The composer's starting draft: blank, or an earlier ask asked again. */
function draftOf(initial, selectedIds) {
  const asked = initial?.questions || [];
  // An earlier ask about ticked calls doesn't keep their ids, so asking it
  // again chooses no scope (never All in its place).
  const selectionLost =
    initial?.selection_kind === "calls" &&
    !SCOPES.some((one) => one.label === initial?.note);
  return {
    // A saved result keeps its categories but not their definitions.
    definitionsDropped: asked.some(
      (one) => one.answer_type === ANSWER_TYPES.CATEGORY,
    ),
    questions: asked.length
      ? asked.slice(0, MAX_ASK_QUESTIONS).map((one) =>
          blank({
            question: one.name,
            answerType: one.answer_type,
            categories:
              one.answer_type === ANSWER_TYPES.CATEGORY ? one.labels : [],
          }),
        )
      : [blank()],
    reads: readsOfKinds(asked[0]?.kinds) || READS[0].value,
    scope: selectedIds?.length
      ? SELECTED_SCOPE.value
      : selectionLost
        ? ""
        : SCOPES.find((one) => one.label === initial?.note)?.value ||
          SCOPES[0].value,
  };
}

export default function AskTrialsComposer({
  executionId,
  runLabel,
  calls,
  initial = null,
  selectedIds = null,
  onSelectionUsed,
  disabledReason = null,
  onCancel,
  onLaunched,
  onMaybeLaunched,
}) {
  const [start] = useState(() => draftOf(initial, selectedIds));
  const [questions, setQuestions] = useState(start.questions);
  const [reads, setReads] = useState(start.reads);
  const [scope, setScope] = useState(start.scope);

  const scopeIds = {
    failed: calls.failedIds,
    passed: calls.passedIds,
    selected: selectedIds || [],
  };
  // Ticked calls handed over from the table come first, as their own scope.
  const scopes = selectedIds?.length ? [SELECTED_SCOPE, ...SCOPES] : SCOPES;
  const options = scopes
    .map((one) => ({
      ...one,
      n: one.value === "all" ? calls.count : scopeIds[one.value].length,
    }))
    .filter(
      (one) =>
        one.value === "all" ||
        one.value === SELECTED_SCOPE.value ||
        one.value === scope ||
        (calls.complete && one.n > 0),
    );
  const requested = options.find((one) => one.value === scope)?.n ?? 0;
  const overLimit = requested > MAX_ASK_CALLS;
  // The questions the answer cap leaves for this many trials (5 up to 200).
  const questionCap = Math.max(
    1,
    Math.min(
      MAX_ASK_QUESTIONS,
      Math.floor(MAX_ASK_ANSWERS / Math.max(1, requested)),
    ),
  );

  const ready = questions.filter(typed);
  const invalid = questions.some((one) => !!errorOf(one));
  const kinds = READS.find((one) => one.value === reads)?.kinds;
  const label = scopes.find((one) => one.value === scope)?.label;
  const bodyKey = JSON.stringify(
    askBody(
      scope === "all"
        ? { kind: "runs" }
        : { kind: "calls", callIds: scopeIds[scope], note: label },
      ready.map((one) => {
        const labels =
          one.answerType === ANSWER_TYPES.CATEGORY
            ? cleanCategories(one.categories)
            : undefined;
        return {
          question: one.question,
          answerType: one.answerType,
          labels,
          descriptions: labels ? cleanDefinitions(one.definitions, labels) : {},
          kinds,
        };
      }),
    ),
  );
  // The same request object for as long as its contents stay the same, so a
  // check is sent only when what would be asked changes.
  const body = useMemo(() => JSON.parse(bodyKey), [bodyKey]);
  const canCheck =
    !!executionId &&
    ready.length > 0 &&
    !invalid &&
    requested > 0 &&
    !overLimit &&
    ready.length <= questionCap &&
    !disabledReason;

  const {
    check,
    checking,
    error,
    retryable,
    recheck,
    notice,
    clearNotice,
    unanswered,
    launching,
    launch,
    canLaunch,
  } = useAskCheck({
    executionId,
    body,
    canCheck,
    stale: STALE,
    checkFailed: "Couldn't check these trials",
    launchFailed: "Couldn't start the ask",
    onLaunched: (askId) => {
      if (scope === SELECTED_SCOPE.value) onSelectionUsed?.();
      onLaunched(askId);
    },
    onMaybeLaunched,
  });

  const edit = (index, next) => {
    clearNotice();
    setQuestions((current) =>
      current.map((one, at) => (at === index ? { ...one, ...next } : one)),
    );
  };
  const pickExample = (example) => {
    clearNotice();
    const next = blank(example);
    setQuestions((current) => {
      const empty = current.findIndex((one) => !typed(one));
      if (empty >= 0)
        return current.map((one, at) => (at === empty ? next : one));
      return current.length < MAX_ASK_QUESTIONS ? [...current, next] : current;
    });
  };

  // Every question reads the same parts, so the first one's counts hold.
  const checked = check?.questions?.[0] ?? null;
  const shownN = checked ? checked.ready : requested;

  return (
    <Box
      sx={{
        maxWidth: 760,
        display: "flex",
        flexDirection: "column",
        minHeight: "calc(100vh - 200px)",
      }}
    >
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        Answers from saved trials. Your agent isn&apos;t run again.{" "}
        <Link
          href={DOCS_HREF}
          target="_blank"
          rel="noopener noreferrer"
          sx={{ color: "text.primary" }}
        >
          Learn more
        </Link>
      </Typography>

      <Stack spacing={2.5} sx={{ mt: 3 }}>
        <ScopePicker
          scope={scope}
          options={options}
          onScope={(value) => {
            clearNotice();
            setScope(value);
          }}
          runLabel={runLabel}
        />
        {scope === "" && (
          <Alert severity="info" data-testid="ask-scope-lost">
            Pick which trials to read. The earlier ask&apos;s selection
            isn&apos;t kept.
          </Alert>
        )}

        {questions.map((one, index) => (
          <QuestionEditor
            key={one.id}
            index={index}
            value={one}
            error={errorOf(one) || undefined}
            maxCategories={MAX_ASK_CATEGORIES}
            placeholder="Did the agent explain its decision clearly?"
            onChange={(next) => edit(index, next)}
            onRemove={
              questions.length > 1
                ? () =>
                    setQuestions((current) =>
                      current.filter((_, at) => at !== index),
                    )
                : undefined
            }
          />
        ))}

        {start.definitionsDropped && (
          <Alert severity="info" data-testid="ask-again-definitions">
            Category definitions aren&apos;t kept with a result. Add them again
            where a category&apos;s name alone doesn&apos;t make it clear.
          </Alert>
        )}

        {questions.length < questionCap && (
          <Stack direction="row" alignItems="center" spacing={1}>
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:add-linear" width={14} />}
              onClick={() => setQuestions((current) => [...current, blank()])}
              sx={{ color: "text.primary" }}
            >
              Add another question
            </Button>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {questionCap < MAX_ASK_QUESTIONS
                ? `Up to ${questionCap} for ${requested} trials (one ask gives up to ${MAX_ASK_ANSWERS.toLocaleString("en-US")} answers)`
                : `Up to ${MAX_ASK_QUESTIONS} in one pass`}
            </Typography>
          </Stack>
        )}

        <Box>
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 500,
              color: "text.tertiary",
              mb: 0.75,
            }}
          >
            Try one
          </Typography>
          <Stack direction="row" flexWrap="wrap" gap={0.75}>
            {TRY_ONE.map((example) => (
              <Chip
                key={example.question}
                size="small"
                variant="outlined"
                label={example.question}
                onClick={() => pickExample(example)}
              />
            ))}
          </Stack>
        </Box>

        <Box>
          <FieldLabel>Reads</FieldLabel>
          <TextField
            select
            size="small"
            value={reads}
            onChange={(event) => setReads(event.target.value)}
            sx={{ minWidth: 280 }}
            inputProps={{ "aria-label": "Reads" }}
          >
            {READS.map((one) => (
              <MenuItem key={one.value} value={one.value}>
                {one.label}
              </MenuItem>
            ))}
          </TextField>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
          >
            {READS.find((one) => one.value === reads)?.about}
          </Typography>
        </Box>

        <ScopeReview
          requested={requested}
          checked={checked}
          checking={checking}
        />

        {calls.error && (
          <Alert severity="error" data-testid="ask-calls-error">
            {calls.error?.message || "Couldn't read this run's trials"}
          </Alert>
        )}
        {overLimit && (
          <Alert severity="warning" data-testid="ask-over-limit">
            {`One ask reads up to ${MAX_ASK_CALLS} trials; this choice has ${requested}.`}
          </Alert>
        )}
        <AskRefusal
          testId="ask-refusal"
          refusal={check?.refusal}
          onRetry={recheck}
        />
        {ready.length > questionCap && (
          <Alert severity="warning" data-testid="ask-over-answers">
            {`One ask gives up to ${MAX_ASK_ANSWERS.toLocaleString("en-US")} answers: ${requested} trials take up to ${questionCap} ${questionCap === 1 ? "question" : "questions"}. Remove one or pick fewer trials.`}
          </Alert>
        )}
        <AskFailure
          testId="ask-error"
          notice={notice}
          error={error}
          retryable={retryable}
          unanswered={unanswered}
          onRetry={recheck}
        />
      </Stack>

      <AskFooter
        check={check}
        waiting="the cost shows once a question is typed"
        shownN={shownN}
        canLaunch={canLaunch}
        launching={launching}
        onLaunch={launch}
        onCancel={onCancel}
        aside={
          disabledReason ||
          `${Math.max(1, ready.length)} ${ready.length > 1 ? "questions" : "question"}`
        }
      />
    </Box>
  );
}
AskTrialsComposer.propTypes = {
  executionId: PropTypes.string,
  runLabel: PropTypes.string.isRequired,
  // useRunCallIndex: the run's calls, for the scope counts and call ids.
  calls: PropTypes.shape({
    count: PropTypes.number,
    complete: PropTypes.bool,
    failedIds: PropTypes.arrayOf(PropTypes.string),
    passedIds: PropTypes.arrayOf(PropTypes.string),
    error: PropTypes.object,
  }).isRequired,
  // An earlier ask's summary, to ask again.
  initial: PropTypes.object,
  // Calls ticked in the run's table, offered as "Selected trials".
  selectedIds: PropTypes.arrayOf(PropTypes.string),
  // Called just before onLaunched when the launch used those calls.
  onSelectionUsed: PropTypes.func,
  disabledReason: PropTypes.string,
  onCancel: PropTypes.func,
  onLaunched: PropTypes.func.isRequired,
  // A launch got no answer and may have started an ask: read the results again.
  onMaybeLaunched: PropTypes.func,
};
