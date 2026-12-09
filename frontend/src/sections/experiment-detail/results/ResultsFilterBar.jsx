// The filter bar of the results view: one input above the grid that takes
// the strict `filter=` expression of the results read (`op(field, value)`
// conditions joined by `and(...)`, `or(...)` and `not(...)`). Enter asks the read first and applies only
// an expression it accepts, so a refused one leaves the grid on its last good
// rows and shows the parser's message and position under the input. Clearing
// the input removes the filter. The page keeps the applied expression in the
// URL (`filter=`); the read ANDs it with the movement filter of the chips.
import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, InputAdornment } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import {
  combineFilterExpressions,
  filterSizeRefusal,
  movementExpression,
  resultsFilterError,
  runResultsFilterCheck,
} from "src/api/develop/run-results";

export const RESULTS_FILTER_FIELDS = [
  "run_id",
  "status",
  "eval.<evaluator id>",
  "eval.<evaluator id>.passed",
  "vs_baseline.<evaluator id>",
];
// Plain words in and under the input; the exact syntax and field names are
// in the info button beside it.
const HELP =
  "Filter rows by status, run or evaluator score. Press Enter to apply.";
const PLACEHOLDER = "Filter rows by status, run or score";
const SYNTAX = [
  "Syntax",
  'and(eq(status, "error"), lt(eval.<id>, 0.5))',
  "Combine conditions with and(...), or(...) and not(...)",
  'or(eq(status, "error"), not(lt(eval.<id>, 0.5)))',
  "",
  "Fields",
  ...RESULTS_FILTER_FIELDS,
];
const EVALUATOR_ID =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The typed text around `position`, with a marker where the parser stopped. */
function nearPosition(text, position) {
  const at = Math.min(Math.max(position, 0), text.length);
  const before = text.slice(Math.max(0, at - 16), at);
  const after = text.slice(at, at + 8);
  return `${at > 16 ? "…" : ""}${before}‸${after}${at + 8 < text.length ? "…" : ""}`;
}

/** The evaluators an expression can name, as `<name>: eval.<id>` lines. */
function evaluatorLines(metrics) {
  return (metrics ?? [])
    .filter((m) => EVALUATOR_ID.test(String(m?.key ?? "")))
    .map((m) => `${m.name ?? m.key}: eval.${m.key}`);
}

/** The info button's text: the syntax, the fields and the evaluator ids. */
export function filterSyntaxText(metrics) {
  const evaluators = evaluatorLines(metrics);
  return [
    ...SYNTAX,
    ...(evaluators.length ? ["", "Evaluators", ...evaluators] : []),
  ].join("\n");
}

export default function ResultsFilterBar({
  datasetId,
  view,
  value,
  onApply,
  readError,
  metrics,
}) {
  const queryClient = useQueryClient();
  const inputId = useId();
  const inputRef = useRef(null);
  const [draft, setDraft] = useState(value ?? "");
  const [refusal, setRefusal] = useState(null);
  const [asking, setAsking] = useState(false);
  // Only the latest Enter may apply or refuse (an older answer is stale).
  const asked = useRef(0);

  // The applied expression changed outside the bar (a link, Back, a saved
  // view, Reset): show it and drop a refusal of an earlier text.
  useEffect(() => {
    asked.current += 1;
    setDraft(value ?? "");
    setRefusal(null);
    setAsking(false);
  }, [value]);

  const combined = Boolean(movementExpression(view?.pills));
  // A link whose expression the page's read refused: the same words.
  const linkRefusal =
    !refusal && draft.trim() === (value ?? "") && value
      ? resultsFilterError(readError, { combined })
      : null;
  const shown = refusal ?? linkRefusal;
  const shownText = refusal ? refusal.text : value ?? "";

  // Put the caret where the parser stopped.
  useEffect(() => {
    const input = inputRef.current;
    if (!refusal || refusal.position == null || !input) return;
    const at = Math.min(
      refusal.position + (refusal.lead ?? 0),
      input.value.length,
    );
    input.focus();
    input.setSelectionRange?.(at, at);
  }, [refusal]);

  const clear = () => {
    asked.current += 1;
    setDraft("");
    setRefusal(null);
    setAsking(false);
    inputRef.current?.focus();
    if (value) onApply(null);
  };

  const apply = async () => {
    const text = draft.trim();
    if (!text) {
      clear();
      return;
    }
    if (text === value && !shown) return;
    const ask = ++asked.current;
    setAsking(true);
    // What the page will send is the typed text with the movement chips'
    // conditions: refuse a combination the read would refuse for its size.
    const tooBig = filterSizeRefusal(
      combineFilterExpressions(text, movementExpression(view?.pills)),
    );
    if (tooBig) {
      setAsking(false);
      setRefusal({
        message: tooBig,
        position: null,
        text,
        lead: draft.length - draft.trimStart().length,
      });
      return;
    }
    try {
      // The typed expression is asked alone (without the movement pills):
      // a bare comma list is refused the same with or without them. One
      // small page is enough to learn whether the read accepts it.
      await queryClient.fetchQuery({
        ...runResultsFilterCheck(datasetId, { ...view, filter: text }),
        meta: { errorHandled: true },
      });
    } catch (error) {
      if (ask !== asked.current) return;
      setAsking(false);
      const parsed = resultsFilterError(error);
      if (parsed) {
        const lead = draft.length - draft.trimStart().length;
        setRefusal({ ...parsed, text, lead });
        return;
      }
      // Any other failure is the page's to show (its read fails the same).
    }
    if (ask !== asked.current) return;
    setAsking(false);
    setRefusal(null);
    onApply(text);
  };

  const evaluators = evaluatorLines(metrics);
  const syntaxHelp = filterSyntaxText(metrics);
  // One live region stays mounted; only its content changes.
  const helperText = (
    <Box component="span" aria-live="polite">
      {shown ? (
        <Box component="span" data-testid="results-filter-error">
          {shown.message}
          {shown.position != null ? (
            <Box
              component="span"
              data-testid="results-filter-position"
              sx={{ display: "block", typography: "code_sm" }}
            >
              {`Position ${shown.position}: ${nearPosition(shownText, shown.position)}`}
            </Box>
          ) : null}
        </Box>
      ) : (
        <Box component="span" data-testid="results-filter-help">
          {asking ? "Checking the expression…" : HELP}
        </Box>
      )}
    </Box>
  );

  return (
    <FormSearchField
      fullWidth
      id={inputId}
      searchQuery={draft}
      placeholder={PLACEHOLDER}
      onChange={(e) => {
        const next = e.target.value;
        // Typing makes an answer for the earlier text stale.
        asked.current += 1;
        setAsking(false);
        setDraft(next);
        if (refusal) setRefusal(null);
        // Clearing the input removes the filter (nothing to ask the read).
        if (!next.trim()) clear();
      }}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault();
          apply();
        } else if (e.key === "Escape" && draft !== (value ?? "")) {
          e.stopPropagation();
          asked.current += 1;
          setDraft(value ?? "");
          setRefusal(null);
          setAsking(false);
        }
      }}
      error={Boolean(shown)}
      helperText={helperText}
      inputRef={inputRef}
      inputProps={{
        "aria-label": "Filter expression",
        "aria-busy": asking || undefined,
        spellCheck: false,
        autoComplete: "off",
      }}
      FormHelperTextProps={{ sx: { mx: 0 } }}
      InputProps={{
        startAdornment: (
          <InputAdornment position="start">
            <Iconify
              icon="solar:filter-linear"
              width={16}
              sx={{ color: "text.secondary" }}
            />
          </InputAdornment>
        ),
        endAdornment: (
          <InputAdornment position="end">
            <CustomTooltip
              show
              size="small"
              placement="top"
              arrow
              title={
                <Box
                  component="span"
                  data-testid="results-filter-syntax"
                  sx={{ whiteSpace: "pre-line" }}
                >
                  {syntaxHelp}
                </Box>
              }
            >
              <IconButton
                size="small"
                aria-label={
                  evaluators.length
                    ? "Filter syntax and evaluator ids"
                    : "Filter syntax"
                }
              >
                <Iconify
                  icon="solar:info-circle-linear"
                  width={16}
                  sx={{ color: "text.secondary" }}
                />
              </IconButton>
            </CustomTooltip>
            {draft ? (
              <IconButton
                size="small"
                aria-label="Clear filter"
                onClick={clear}
              >
                <Iconify
                  icon="solar:close-circle-linear"
                  width={16}
                  sx={{ color: "text.secondary" }}
                />
              </IconButton>
            ) : null}
          </InputAdornment>
        ),
      }}
      sx={{
        "& .MuiInputBase-input": { typography: "code_md" },
        "& .MuiInputBase-input::placeholder": { typography: "s1" },
      }}
      data-testid="results-filter-bar"
    />
  );
}

ResultsFilterBar.propTypes = {
  datasetId: PropTypes.string,
  view: PropTypes.object.isRequired,
  value: PropTypes.string,
  onApply: PropTypes.func.isRequired,
  readError: PropTypes.any,
  metrics: PropTypes.arrayOf(
    PropTypes.shape({ key: PropTypes.string, name: PropTypes.string }),
  ),
};
