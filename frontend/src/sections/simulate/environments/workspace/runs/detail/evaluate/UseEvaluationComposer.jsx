import PropTypes from "prop-types";
import { useEffect, useMemo, useRef, useState } from "react";
import { v4 as uuidv4 } from "uuid";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Link,
  ListSubheader,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";

import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import {
  MAX_ASK_CALLS,
  checkAsk,
  launchAsk,
} from "src/api/simulate-environments/runAsks";
import { useAskEvaluations } from "src/api/simulate-environments/runEvaluations";

import { SCOPES, creditsLabel } from "./askModel";
import {
  EVAL_READS,
  evaluationAskBody,
  evaluationGroupsOf,
  failureTextOf,
  inputsOf,
  isMapped,
  mappingOf,
} from "./evalModel";
import { DOCS_HREF } from "./resultStatus";
import ScopePicker, { FieldLabel, ScopeReview } from "./ScopePicker";

/*
  Use an evaluation: score this run's saved trials with one of the
  environment's evaluations instead of a typed question. Pick it, say which
  part of a trial each input it needs reads, and choose the trials. Nothing
  runs until Evaluate; the result is saved as a new one, and the run's own
  task checks and scores are never rewritten.
*/

// A check waits this long after the last change (as Ask a question does).
const CHECK_DELAY_MS = 500;
// Refusals that mean what the person saw is out of date: check again.
// `answers_changed` and `answers_required`: an ask priced by use is held to
// the number of answers its check showed.
const STALE = new Set([
  "selection_changed",
  "cost_changed",
  "answers_changed",
  "answers_required",
]);

const cellSx = { typography: "s1", color: "text.secondary", py: 0, px: 1.5 };
const headSx = {
  typography: "s2",
  fontWeight: 500,
  color: "text.tertiary",
  bgcolor: "transparent",
  height: TABLE_HEADER_HEIGHT.default,
  py: 0,
  px: 1.5,
};
const groupSx = {
  typography: "s3",
  color: "text.tertiary",
  lineHeight: "28px",
};

/** The evaluation and mapping an earlier result used, to score again. */
const seedOf = (initial) => {
  const used = initial?.questions?.[0]?.configured_eval;
  return {
    evalKey: used?.eval_config_id || used?.name || null,
    picked: used?.mapping || {},
    scope:
      SCOPES.find((one) => one.label === initial?.note)?.value ||
      SCOPES[0].value,
  };
};

export default function UseEvaluationComposer({
  executionId,
  runLabel,
  calls,
  initial = null,
  disabledReason = null,
  onCancel,
  onLaunched,
}) {
  const [start] = useState(() => seedOf(initial));
  const offered = useAskEvaluations(executionId);
  const { applied, platform } = useMemo(
    () => evaluationGroupsOf(offered.evaluations),
    [offered.evaluations],
  );
  const all = useMemo(() => [...applied, ...platform], [applied, platform]);

  const [evalKey, setEvalKey] = useState(null);
  // What each input reads, per evaluation, so changing the evaluation back
  // and forth keeps the person's choices.
  const [pickedBy, setPickedBy] = useState({});
  const [scope, setScope] = useState(start.scope);
  const [check, setCheck] = useState(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState(null);
  // A failed check with no code (the network, a timeout) may pass if sent
  // again; a coded refusal says why and stands until something changes.
  const [errorCoded, setErrorCoded] = useState(false);
  const [notice, setNotice] = useState(null);
  const [recheck, setRecheck] = useState(0);
  const [launching, setLaunching] = useState(false);
  const requestRef = useRef(0);
  const launchingRef = useRef(false);

  // The one being asked again, else the first the environment has applied.
  const evaluation =
    all.find((one) => one.key === evalKey) ||
    all.find(
      (one) =>
        start.evalKey && [one.eval_config_id, one.name].includes(start.evalKey),
    ) ||
    all[0] ||
    null;
  const picked = {
    ...(evaluation &&
    [evaluation.eval_config_id, evaluation.name].includes(start.evalKey)
      ? start.picked
      : {}),
    ...(pickedBy[evaluation?.key] || {}),
  };
  const inputs = inputsOf(evaluation);
  const mapping = mappingOf(evaluation, picked);
  const mapped = !!evaluation && isMapped(mapping);

  const scopeIds = { failed: calls.failedIds, passed: calls.passedIds };
  const options = SCOPES.map((one) => ({
    ...one,
    n: one.value === "all" ? calls.count : scopeIds[one.value].length,
  })).filter(
    (one) =>
      one.value === "all" ||
      one.value === scope ||
      (calls.complete && one.n > 0),
  );
  const requested = options.find((one) => one.value === scope)?.n ?? 0;
  const overLimit = requested > MAX_ASK_CALLS;

  const label = SCOPES.find((one) => one.value === scope)?.label;
  const bodyKey = JSON.stringify(
    mapped
      ? evaluationAskBody(
          scope === "all"
            ? { kind: "runs" }
            : { kind: "calls", callIds: scopeIds[scope], note: label },
          evaluation,
          mapping,
        )
      : null,
  );
  // The same request object for as long as its contents stay the same, so a
  // check is sent only when what would be asked changes.
  const body = useMemo(() => JSON.parse(bodyKey), [bodyKey]);
  const canCheck =
    !!executionId && !!body && requested > 0 && !overLimit && !disabledReason;

  // Any change throws the last check away; the new one is sent once the
  // person stops changing things. Nothing is written by a check.
  useEffect(() => {
    requestRef.current += 1;
    const request = requestRef.current;
    setCheck(null);
    setError(null);
    if (!canCheck) {
      setChecking(false);
      return undefined;
    }
    setChecking(true);
    const timer = setTimeout(async () => {
      try {
        const result = await checkAsk(executionId, body);
        // One key per check, so a launch sent again returns the same ask.
        if (request === requestRef.current)
          setCheck({ ...result, launchKey: uuidv4() });
      } catch (failure) {
        if (request === requestRef.current) {
          setError(failureTextOf(failure, "Couldn't check these trials"));
          setErrorCoded(!!failure?.code);
        }
      } finally {
        if (request === requestRef.current) setChecking(false);
      }
    }, CHECK_DELAY_MS);
    return () => clearTimeout(timer);
  }, [body, canCheck, executionId, recheck]);

  const pick = (input, read) => {
    setNotice(null);
    setPickedBy((current) => ({
      ...current,
      [evaluation.key]: { ...current[evaluation.key], [input.key]: read },
    }));
  };

  const launch = async () => {
    if (launchingRef.current || !check || !body) return;
    launchingRef.current = true;
    setLaunching(true);
    setNotice(null);
    try {
      const launched = await launchAsk(executionId, body, check);
      onLaunched(launched.id);
    } catch (failure) {
      setNotice(failureTextOf(failure, "Couldn't start the evaluation"));
      if (STALE.has(failure?.code)) setRecheck((n) => n + 1);
    } finally {
      launchingRef.current = false;
      setLaunching(false);
    }
  };

  const checked = check?.questions?.[0] ?? null;
  const shownN = checked ? checked.ready : requested;
  const canLaunch =
    !!check &&
    !check.refusal &&
    check.answers > 0 &&
    !checking &&
    !launching &&
    !disabledReason;
  const price = check
    ? creditsLabel(check.credits_estimate) ||
      (check.priced_by_use?.length
        ? "priced on what it uses"
        : "no credits charged")
    : mapped
      ? "the cost shows once the trials are checked"
      : "the cost shows once every field is mapped";

  const row = (one) => (
    <MenuItem key={one.key} value={one.key}>
      <Box sx={{ minWidth: 0 }}>
        <Typography sx={{ typography: "s1", color: "text.primary" }}>
          {one.name}
        </Typography>
        {one.description && (
          <Typography noWrap sx={{ typography: "s3", color: "text.tertiary" }}>
            {one.description}
          </Typography>
        )}
      </Box>
    </MenuItem>
  );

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
        Scores saved trials. Your agent isn&apos;t run again.{" "}
        <Link
          href={DOCS_HREF}
          target="_blank"
          rel="noopener noreferrer"
          sx={{ color: "text.primary" }}
        >
          Learn more
        </Link>
      </Typography>
      <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}>
        The result is saved as a new one. This run&apos;s own results are never
        rewritten.
      </Typography>

      {offered.isLoading ? (
        <Box sx={{ mt: 3 }}>
          <CircularProgress size={20} />
        </Box>
      ) : offered.error ? (
        <Alert severity="error" sx={{ mt: 3 }} data-testid="eval-offer-error">
          {offered.error?.message ||
            "Couldn't read the evaluations this run can use"}
        </Alert>
      ) : !all.length && offered.unavailable ? (
        <Alert severity="info" sx={{ mt: 3 }} data-testid="eval-unavailable">
          {offered.unavailable.message}
        </Alert>
      ) : !all.length ? (
        <Typography
          sx={{ typography: "s1", color: "text.secondary", mt: 3 }}
          data-testid="eval-none"
        >
          No evaluations can score this run&apos;s trials yet.
        </Typography>
      ) : (
        <Stack spacing={2.5} sx={{ mt: 3 }}>
          <Box>
            <FieldLabel>Evaluation</FieldLabel>
            <TextField
              select
              size="small"
              value={evaluation?.key ?? ""}
              onChange={(event) => {
                setNotice(null);
                setEvalKey(event.target.value);
              }}
              inputProps={{ "aria-label": "Evaluation" }}
              SelectProps={{
                renderValue: (value) =>
                  all.find((one) => one.key === value)?.name ?? "",
              }}
              sx={{ minWidth: 320, maxWidth: "100%" }}
            >
              {applied.length > 0 && (
                <ListSubheader sx={groupSx}>
                  Applied to this environment
                </ListSubheader>
              )}
              {applied.map(row)}
              {platform.length > 0 && (
                <ListSubheader sx={groupSx}>Platform evaluations</ListSubheader>
              )}
              {platform.map(row)}
            </TextField>
            {evaluation?.description && (
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
              >
                {evaluation.description}
              </Typography>
            )}
          </Box>

          <Box>
            <FieldLabel>Fields it needs</FieldLabel>
            <Table size="small" sx={{ maxWidth: 560 }}>
              <TableHead>
                <TableRow>
                  <TableCell sx={{ ...headSx, width: 180 }}>Field</TableCell>
                  <TableCell sx={headSx}>Reads</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {inputs.map((input) => (
                  <TableRow key={input.key} sx={{ height: ROW_HEIGHT.default }}>
                    <TableCell
                      sx={{ ...cellSx, color: "text.primary", fontWeight: 500 }}
                    >
                      {input.label}
                    </TableCell>
                    <TableCell sx={{ ...cellSx, py: 0.5 }}>
                      <TextField
                        select
                        size="small"
                        value={mapping[input.key] || ""}
                        onChange={(event) => pick(input, event.target.value)}
                        SelectProps={{
                          displayEmpty: true,
                          renderValue: (value) =>
                            EVAL_READS.find((one) => one.value === value)
                              ?.label ?? "Choose what it reads",
                        }}
                        inputProps={{ "aria-label": `${input.label} reads` }}
                        sx={{ minWidth: 220 }}
                      >
                        {EVAL_READS.map((one) => (
                          <MenuItem key={one.value} value={one.value}>
                            {one.label}
                          </MenuItem>
                        ))}
                      </TextField>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
            {!mapped && (
              <Typography
                sx={{ typography: "s3", color: "text.tertiary", mt: 0.75 }}
                data-testid="eval-unmapped"
              >
                Choose what every field reads to continue.
              </Typography>
            )}
          </Box>

          <ScopePicker
            scope={scope}
            options={options}
            onScope={(value) => {
              setNotice(null);
              setScope(value);
            }}
            runLabel={runLabel}
          />

          <ScopeReview
            requested={requested}
            checked={checked}
            checking={checking}
          />

          {calls.error && (
            <Alert severity="error" data-testid="eval-calls-error">
              {calls.error?.message || "Couldn't read this run's trials"}
            </Alert>
          )}
          {overLimit && (
            <Alert severity="warning" data-testid="eval-over-limit">
              {`One evaluation reads up to ${MAX_ASK_CALLS} trials; this choice has ${requested}.`}
            </Alert>
          )}
          {check?.refusal && (
            <Alert severity="warning" data-testid="eval-refusal">
              {check.refusal.message}
            </Alert>
          )}
          {(notice || error) && (
            <Alert
              severity="error"
              data-testid="eval-error"
              action={
                error && !notice && !errorCoded ? (
                  <Button
                    color="inherit"
                    size="small"
                    onClick={() => setRecheck((n) => n + 1)}
                  >
                    Check again
                  </Button>
                ) : undefined
              }
            >
              {notice || error}
            </Alert>
          )}
        </Stack>
      )}

      {/* Pinned to the bottom while the form is short, and sticky once it
          scrolls, as on Ask a question. */}
      <Stack
        spacing={0.75}
        sx={{
          mt: "auto",
          position: "sticky",
          bottom: 0,
          zIndex: 1,
          bgcolor: "background.paper",
          borderTop: 1,
          borderColor: "divider",
          py: 1.5,
        }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          Extra to the run&apos;s task checks · {price}.
        </Typography>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          <Button
            variant="contained"
            color="primary"
            disabled={!canLaunch}
            onClick={launch}
          >
            {launching
              ? "Starting…"
              : `Evaluate ${shownN} ${shownN === 1 ? "trial" : "trials"}`}
          </Button>
          {onCancel && (
            <Button onClick={onCancel} sx={{ color: "text.secondary" }}>
              Cancel
            </Button>
          )}
          {disabledReason && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {disabledReason}
            </Typography>
          )}
        </Stack>
      </Stack>
    </Box>
  );
}
UseEvaluationComposer.propTypes = {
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
  // An earlier evaluation result's summary, to score again.
  initial: PropTypes.object,
  disabledReason: PropTypes.string,
  onCancel: PropTypes.func,
  onLaunched: PropTypes.func.isRequired,
};
