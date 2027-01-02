import PropTypes from "prop-types";
import { useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  TextField,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import {
  creditsFromCents,
  formatRunCreditsWithUnit,
} from "src/api/simulate-environments/runCost";
import PreviewExamples from "src/sections/projects/Insights/PreviewExamples";
import { insightsErrorMessage } from "src/sections/projects/Insights/insightsApi";
import { errorStatus } from "src/sections/projects/requestErrors";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useCancellable } from "src/sections/projects/Insights/insightsHooks";
import { ErrorText } from "src/sections/projects/Insights/parts";

import {
  fetchRunConfigs,
  previewRunReport,
  runConfigBody,
  runInsightsKeys,
  startRunReport,
  useRunReportCost,
} from "src/api/simulate-environments/runInsights";
import {
  RUN_TEMPLATES,
  reportBlockReason,
  reportDraft,
  templateOf,
} from "./runInsightsModel";
import { MAX_REPORT_CALLS } from "src/api/simulate-environments/runReportLimits";

/*
  New report: Observe's report builder for a run. Pick a template (or ask a
  question of your own), preview it on three trials, then run it. A report
  reads every finished trial of the run; the server counts them and prices
  the report. The preview is charged; nothing else is spent before Run
  report.
*/
const FieldLabel = ({ children, id }) => (
  <Typography
    id={id}
    sx={{ typography: "s1", fontWeight: 500, color: "text.primary", mb: 0.75 }}
  >
    {children}
  </Typography>
);
FieldLabel.propTypes = { children: PropTypes.node, id: PropTypes.string };

function TemplateCard({ template, selected, onPick }) {
  return (
    <ButtonBase
      role="radio"
      aria-checked={selected}
      onClick={() => onPick(template.id)}
      sx={{
        width: "100%",
        justifyContent: "flex-start",
        textAlign: "left",
        gap: 1.25,
        px: 1.5,
        minHeight: 48,
        border: "1px solid",
        borderRadius: "8px",
        // Selected: text.secondary at rest and on hover; hover border.hover;
        // keyboard focus border.focus.
        borderColor: selected ? "text.secondary" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        "&:hover": {
          borderColor: selected ? "text.secondary" : "border.hover",
        },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 1,
        },
      }}
    >
      <Iconify
        icon={template.icon}
        width={14}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          sx={{ typography: "s1", fontWeight: 500, color: "text.primary" }}
        >
          {template.title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {template.about}
        </Typography>
      </Box>
      {selected && (
        <Iconify
          icon="solar:check-linear"
          width={14}
          sx={{ color: "text.primary", flexShrink: 0 }}
        />
      )}
    </ButtonBase>
  );
}
TemplateCard.propTypes = {
  template: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  onPick: PropTypes.func.isRequired,
};

export default function NewRunReport({
  executionId,
  runLabel,
  initial,
  disabledReason = null,
  onCancel,
  onStarted,
}) {
  const queryClient = useQueryClient();
  const [templateId, setTemplateId] = useState(
    templateOf(initial?.templateId).id,
  );
  const [question, setQuestion] = useState(
    templateOf(initial?.templateId).id === "custom"
      ? initial?.question || ""
      : "",
  );
  const previewing = useCancellable("The preview could not be made.");
  const starting = useCancellable(
    "The report could not be started.",
    "Couldn't start right now. Try again in a moment.",
  );
  // Run again keeps its report (a new run of it) while its template and
  // question stay; a changed question is a new report.
  const rerunOf =
    initial?.configId &&
    templateId === templateOf(initial.templateId).id &&
    (templateId !== "custom" ||
      question.trim() === String(initial.question || "").trim())
      ? initial.configId
      : null;

  // Not asked where reports can't be started here: the server would refuse.
  const cost = useRunReportCost(executionId, { enabled: !disabledReason });
  const count = cost.data?.calls ?? null;
  const maxCalls = cost.data?.maxCalls ?? MAX_REPORT_CALLS;
  const credits = cost.data?.credits || null;
  // A run the server won't report on (not finished, no finished trials, more
  // than a report reads) is refused with its reason.
  const costReason = cost.isError
    ? insightsErrorMessage(
        cost.error,
        "This run's trials could not be counted.",
      )
    : cost.isLoading
      ? "Counting this run's trials…"
      : null;
  const blocked =
    reportBlockReason({ templateId, question, calls: count, maxCalls }) ||
    costReason;
  const draft = reportDraft({ templateId, question });
  const busy =
    previewing.state.status === "busy" || starting.state.status === "busy";

  const pick = (id) => {
    setTemplateId(id);
    previewing.reset();
  };
  const preview = () =>
    previewing.run((signal) =>
      previewRunReport({ executionId, draft }, signal),
    );
  // Set when a start's answer never came back (no response at all): the server may have made
  // the report. Holds the reports known before that start.
  const lost = useRef(null);
  // The list and each report under it: a rerun's report must show its new run (Reading), not
  // the last one, and the price read before is stale. Also after a dropped start: the server
  // may have made, and charged, the report before the request went.
  const refresh = () => {
    queryClient.invalidateQueries({
      queryKey: runInsightsKeys.configs(executionId),
    });
    queryClient.invalidateQueries({
      queryKey: runInsightsKeys.cost(executionId),
    });
  };
  const run = () =>
    starting.run(async (signal) => {
      const body = runConfigBody(draft);
      let created;
      if (lost.current && !rerunOf) {
        // A second start would make, and charge, a second report: read the list first and
        // open the one the lost start made.
        const known = lost.current;
        const now = await fetchRunConfigs(executionId, signal);
        const made = now.find(
          (one) =>
            !known.has(one.id) &&
            one.lens === body.lens &&
            one.question === body.question,
        );
        if (made) created = { config_id: made.id, run_id: made.latest_run?.id };
      }
      if (!created) {
        // The reports known before this start. Unknown while the list is not loaded: every
        // report would then look new to a retry.
        const cached = queryClient.getQueryData(
          runInsightsKeys.configs(executionId),
        );
        const known = Array.isArray(cached)
          ? new Set(cached.map((one) => one.id))
          : null;
        try {
          created = await startRunReport({
            executionId,
            draft,
            configId: rerunOf,
          });
        } catch (error) {
          // No response: the outcome is unknown. A refusal has one, and made nothing.
          // No status at all: nothing answered, so the outcome is unknown. A refusal has one
          // (the app's axios keeps it as `statusCode`) and made nothing.
          const unanswered = errorStatus(error) == null;
          if (unanswered) {
            if (known) lost.current = lost.current || known;
            refresh();
          } else lost.current = null;
          throw error;
        }
      }
      lost.current = null;
      refresh();
      // The report was made, so it is kept; a person who cancelled or switched away while
      // it started has left, and the page stays where they went.
      if (!signal.aborted) onStarted(created.config_id, created.run_id);
      return created;
    });

  const reason = disabledReason || blocked;
  const previewState = previewing.state;
  const startState = starting.state;

  return (
    <Box sx={{ maxWidth: 760 }}>
      <Typography component="h2" sx={{ typography: "m1", fontWeight: 600 }}>
        New report
      </Typography>
      <Typography sx={{ typography: "s1", color: "text.secondary", mt: 0.5 }}>
        Reads this run&apos;s saved trials and groups them, with the trials
        behind every finding. Your agent isn&apos;t run again.
      </Typography>

      <Stack spacing={2.5} sx={{ mt: 3 }}>
        <Box>
          <FieldLabel id="run-report-template">
            What do you want to know?
          </FieldLabel>
          <Stack
            spacing={1}
            role="radiogroup"
            aria-labelledby="run-report-template"
          >
            {RUN_TEMPLATES.map((template) => (
              <TemplateCard
                key={template.id}
                template={template}
                selected={templateId === template.id}
                onPick={pick}
              />
            ))}
          </Stack>
        </Box>

        {templateId === "custom" && (
          <Box>
            <FieldLabel>Your question</FieldLabel>
            <TextField
              fullWidth
              multiline
              minRows={2}
              size="small"
              placeholder="Why do refund requests fail when the caller is pushy?"
              value={question}
              inputProps={{ maxLength: 500, "aria-label": "Your question" }}
              onChange={(event) => {
                setQuestion(event.target.value);
                previewing.reset();
              }}
            />
          </Box>
        )}

        <Box>
          <FieldLabel>Trials read</FieldLabel>
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {count != null
              ? `Every finished trial of ${runLabel}: ${formatCount(count)}.`
              : `Every finished trial of ${runLabel}.`}
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
          >
            Every one is read, never sampled; a report reads up to {maxCalls}{" "}
            trials.
          </Typography>
        </Box>

        <Box>
          <Stack direction="row" alignItems="center" spacing={1}>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={Boolean(reason) || busy || Boolean(credits?.limited)}
              onClick={preview}
            >
              {previewState.status === "busy"
                ? "Reading 3 trials…"
                : "Preview on 3 trials"}
            </Button>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              See how trials will be grouped first. Preview uses credits.
            </Typography>
          </Stack>
          {previewState.status === "error" && (
            <Typography
              sx={{ typography: "s3", color: "status.danger.fg", mt: 1 }}
            >
              <ErrorText
                message={previewState.error}
                billing={previewState.billing}
              />
            </Typography>
          )}
          {previewState.status === "done" && (
            <Box sx={{ mt: 1.5 }}>
              {previewState.data?.length ? (
                <PreviewExamples units={previewState.data} lens={draft.lens} />
              ) : (
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  These trials share no pattern to group.
                </Typography>
              )}
            </Box>
          )}
        </Box>

        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          useFlexGap
          flexWrap="wrap"
          sx={{ pt: 1 }}
        >
          <Button
            variant="contained"
            color="primary"
            disabled={Boolean(reason) || busy || Boolean(credits?.limited)}
            onClick={run}
          >
            {startState.status === "busy" ? "Starting…" : "Run report"}
          </Button>
          {onCancel && (
            <Button onClick={onCancel} sx={{ color: "text.secondary" }}>
              Cancel
            </Button>
          )}
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {reason ||
              [
                `${formatCount(count)} trials`,
                // The price comes in cents. A refused report's price is in the
                // server's own words below.
                credits && !credits.limited
                  ? `about ${formatRunCreditsWithUnit(creditsFromCents(credits.estimate))}`
                  : null,
              ]
                .filter(Boolean)
                .join(" · ")}
          </Typography>
        </Stack>
        {cost.isError && (
          <Box>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              onClick={() => cost.refetch()}
            >
              Retry
            </Button>
          </Box>
        )}
        {credits?.limited && (
          <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
            <ErrorText
              message={
                credits.message || "Your credits don’t cover this report."
              }
              billing={!credits.unavailable}
            />
          </Typography>
        )}
        {startState.status === "error" && (
          <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
            <ErrorText
              message={startState.error}
              billing={startState.billing}
            />
          </Typography>
        )}
      </Stack>
    </Box>
  );
}

NewRunReport.propTypes = {
  executionId: PropTypes.string.isRequired,
  runLabel: PropTypes.string.isRequired,
  initial: PropTypes.shape({
    templateId: PropTypes.string,
    question: PropTypes.string,
    configId: PropTypes.string,
  }),
  disabledReason: PropTypes.string,
  onCancel: PropTypes.func,
  onStarted: PropTypes.func.isRequired,
};
