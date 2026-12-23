import React, { useId } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  Tooltip,
  Typography,
} from "@mui/material";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { creditCount } from "src/sections/projects/LLMTracing/InstantEval/page/askFilter";
import { checksText } from "./insightsFindings";
import {
  formatCost,
  formatCount,
  formatDuration,
  formatWhen,
  humanizeKey,
  unitsRead,
} from "./insightsFormat";
import { lensFor } from "./insightsLenses";
import { engineLabel, samplingText } from "./insightsReport";
import { shownScopeLabel } from "./insightsScope";

const STATUS_LABEL = {
  completed: "Completed",
  failed: "Failed",
  running: "Running",
  pending: "Queued",
};

// What the report itself cost, as the run recorded it when it was charged:
// its credits on Cloud, else its model cost. A ceiling price (a model with no
// listed price) is never shown as what something cost.
function costRow(cost) {
  if (cost?.credits > 0)
    return [
      "Charged",
      cost.unpriced
        ? `${creditCount(cost.credits)}, including calls to a model with no listed price, charged at the highest rate`
        : creditCount(cost.credits),
    ];
  if (cost?.usd > 0)
    return [
      "Model cost",
      cost.unpriced
        ? "Not known: a model it used has no listed price"
        : `${formatCost(cost.usd)} at list prices`,
    ];
  return ["Cost", null];
}

function rowsFor(run, config, { checks = false } = {}) {
  const settings = run.settings || {};
  const result = run.result || {};
  const models = run.models_used || {};
  const lens = settings.lens || config?.lens;
  const analysed = result.totals?.count ?? run.analysed_count;
  const excluded = Number(result.excluded) || 0;
  const failed = Number(result.failed) || 0;
  const skipped = Number(result.skipped) || 0;
  const start = run.started_at || run.created_at;
  return [
    ["Status", STATUS_LABEL[run.status] || run.status],
    [
      "Ran",
      [
        formatWhen(start),
        run.finished_at && `to ${formatWhen(run.finished_at)}`,
        run.finished_at && `(${formatDuration(start, run.finished_at)})`,
      ]
        .filter(Boolean)
        .join(" "),
    ],
    ["Scope", shownScopeLabel(run.scope)],
    ["Sampled", samplingText(run)],
    // Every one it read: those its lens left out are said on their own line.
    [
      "Analysed",
      Number.isFinite(analysed) ? formatCount(unitsRead(run)) : null,
    ],
    [
      "Left out",
      excluded > 0
        ? `${formatCount(excluded)} (${lens === "failures" ? "no agent failure found" : "not relevant to the question"})`
        : null,
    ],
    [
      "Could not be read",
      failed + skipped > 0
        ? [
            failed > 0 && `${formatCount(failed)} failed`,
            skipped > 0 && `${formatCount(skipped)} had nothing to read`,
          ]
            .filter(Boolean)
            .join(", ")
        : null,
    ],
    [
      "Categories",
      run.taxonomy_mode === "classify"
        ? "Sorted into the report's saved categories"
        : `Discovered in this run${result.clustering?.k ? ` from ${result.clustering.k} groups` : ""}`,
    ],
    // How the findings held up when checked: "3 findings verified · 0 dropped".
    ["Checks", checks ? checksText(result.summary, result.engine) : null],
    ["Lens", lensFor(lens).title],
    ["Question", settings.question || config?.question],
    ["What the agent does", settings.agent_description],
    ["Instructions", settings.instructions],
    [
      "Attributes",
      (settings.attributes || [])
        .map(
          (a) =>
            `${humanizeKey(a.key)} (${a.type}${a.filter_by ? ", filters" : ""})`,
        )
        .join(", "),
    ],
    ["Engine", engineLabel(result.engine)],
    [
      "Models",
      [
        models.fast && `read by ${models.fast}`,
        models.thinking && `grouped and written by ${models.thinking}`,
      ]
        .filter(Boolean)
        .join(", "),
    ],
    costRow(result.cost),
  ].filter(([, value]) => value);
}

/** "How this report was made": the run's settings, sample and models. */
export default function MethodNote({ run, config, open, onToggle }) {
  const { inHub } = useInsightsHub();
  const rows = rowsFor(run, config, { checks: inHub });
  return (
    <Box
      id="insights-method"
      component="section"
      sx={{ borderTop: "1px solid", borderColor: "divider", pt: 1 }}
    >
      <Button
        color="inherit"
        onClick={onToggle}
        aria-expanded={open}
        startIcon={
          <Iconify
            icon={
              open
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={16}
          />
        }
        sx={{ px: 0.75, ml: -0.75 }}
      >
        How this report was made
      </Button>
      <Collapse in={open}>
        <Box
          component="dl"
          sx={{
            m: 0,
            pt: 1,
            pb: 1,
            display: "grid",
            gridTemplateColumns: "160px minmax(0, 1fr)",
            rowGap: 0.75,
            columnGap: 2,
          }}
        >
          {rows.map(([label, value]) => (
            <React.Fragment key={label}>
              <Typography
                component="dt"
                variant="body2"
                color="text.secondary"
                sx={{ typography: "m3" }}
              >
                {label}
              </Typography>
              <Typography
                component="dd"
                variant="body2"
                sx={{ m: 0, typography: "s1_2", overflowWrap: "anywhere" }}
              >
                {value}
              </Typography>
            </React.Fragment>
          ))}
        </Box>
      </Collapse>
    </Box>
  );
}

MethodNote.propTypes = {
  run: PropTypes.object.isRequired,
  config: PropTypes.object,
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
};

/**
 * Inside the Insights hub, "How this report was made" is an ⓘ beside the
 * report's meta line that opens the same rows in a popover. `checks` says
 * what the findings were checked against, a line that sits under the
 * findings on the Observe page.
 */
export function MethodInfo({ run, config, checks }) {
  const popover = usePopover();
  const titleId = useId();
  const dialogId = useId();
  const open = Boolean(popover.open);
  const rows = rowsFor(run, config);
  if (checks) rows.push(["Checks", checks]);
  return (
    <>
      {/* As the design: the ⓘ's tooltip names the method and its checks,
          "How this report was made · 3 findings verified · 0 dropped". */}
      <Tooltip
        describeChild
        arrow
        title={
          checks
            ? `How this report was made · ${checks}`
            : "How this report was made"
        }
      >
        <IconButton
          size="small"
          aria-label="How this report was made"
          aria-haspopup="dialog"
          aria-expanded={open}
          aria-controls={open ? dialogId : undefined}
          onClick={popover.onOpen}
          sx={{ p: 0.25, color: "text.tertiary" }}
        >
          <Iconify icon="solar:info-circle-linear" width={13} />
        </IconButton>
      </Tooltip>
      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-left"
        hiddenArrow
        sx={{
          p: 1.5,
          width: 420,
          maxWidth: "calc(100vw - 32px)",
          maxHeight: 480,
          overflowY: "auto",
        }}
        // The paper is what takes focus on open, so it is the named dialog.
        slotProps={{
          paper: {
            role: "dialog",
            id: dialogId,
            "aria-labelledby": titleId,
            "aria-modal": true,
          },
        }}
      >
        <Typography
          id={titleId}
          variant="m3"
          component="h2"
          sx={{ fontWeight: 600, color: "text.primary", mb: 1 }}
        >
          How this report was made
        </Typography>
        <Box
          component="dl"
          sx={{
            m: 0,
            display: "grid",
            gridTemplateColumns: "120px minmax(0, 1fr)",
            rowGap: 0.75,
            columnGap: 1.5,
          }}
        >
          {rows.map(([label, value]) => (
            <React.Fragment key={label}>
              <Typography component="dt" variant="s1" color="text.secondary">
                {label}
              </Typography>
              <Typography
                component="dd"
                variant="s1"
                sx={{ m: 0, color: "text.primary", overflowWrap: "anywhere" }}
              >
                {value}
              </Typography>
            </React.Fragment>
          ))}
        </Box>
      </CustomPopover>
    </>
  );
}

MethodInfo.propTypes = {
  run: PropTypes.object.isRequired,
  config: PropTypes.object,
  checks: PropTypes.string,
};
