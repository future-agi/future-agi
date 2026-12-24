import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CellMarkdown from "src/sections/common/CellMarkdown";
import CompositeResultView from "src/sections/evals/components/CompositeResultView";
import {
  useAddEvaluationFeebackStore,
  useImprovePromptStore,
} from "src/sections/develop-detail/states";
import ErrorLocalizationSection from "./ErrorLocalizationSection";

const directionText = (meta) => {
  const parts = [];
  // Said only when the server says it: no direction is no statement.
  if (meta?.higher_is_better === false) parts.push("Lower is better");
  else if (meta?.higher_is_better === true) parts.push("Higher is better");
  if (Number.isFinite(meta?.pass_threshold))
    parts.push(`pass at ${meta.pass_threshold.toFixed(2)}`);
  if (meta?.version) parts.push(meta.version);
  if (meta?.model) parts.push(`judge ${meta.model}`);
  return parts.join(" · ");
};

/** A composite cell's stored parts (composite_runner `_write_cell`). */
const withChildCounts = (valueInfos) => {
  const count = (status) =>
    valueInfos.children.filter((c) => c?.status === status).length;
  return {
    ...valueInfos,
    total_children: valueInfos.children.length,
    completed_children: count("completed"),
    failed_children: count("failed"),
  };
};

/**
 * What opens under an eval chip (PRODUCT-SPEC §3.4): the judge's reason (a
 * composite: each part's score and reason), Possible error (error
 * localization) unless the eval passed, Add feedback and, for an eval on a
 * Run Prompt output, Improve prompt.
 */
const EvalDetail = ({ ev, row, output, canEdit }) => {
  const { setAddEvaluationFeeback } = useAddEvaluationFeebackStore();
  const { setImprovePrompt } = useImprovePromptStore();
  const cell = ev.cell;
  const status = ev.verdict.status;
  const reason =
    status === "error"
      ? cell?.value_infos?.reason ?? "The eval could not run on this row."
      : ev.reason || cell?.value_infos?.summary;
  const hasParts =
    status !== "error" &&
    Array.isArray(cell?.value_infos?.children) &&
    cell.value_infos.children.length > 0;
  // The server localizes errors for the dataset's own evals only, never for
  // code or composite evals, and skips a pass. A score or a choice has no
  // pass mark here, so the server decides on it.
  const canLocalize =
    ["fail", "neutral"].includes(status) &&
    ev.column.origin_type === "evaluation" &&
    ev.meta?.eval_type !== "code" &&
    ev.meta?.template_type !== "composite" &&
    !cell?.value_infos?.composite_id &&
    Boolean(cell?.cell_id);
  const direction = directionText(ev.meta);

  return (
    <Box
      sx={{
        mt: 0.75,
        p: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Stack direction="row" alignItems="center" gap={0.75} sx={{ mb: 0.5 }}>
        <Typography typography="s2" fontWeight="fontWeightSemiBold">
          {ev.column.name}
        </Typography>
        {direction && (
          <Typography typography="s3" color="text.disabled" noWrap>
            {direction}
          </Typography>
        )}
      </Stack>
      {hasParts ? (
        <CompositeResultView
          compositeResult={withChildCounts(cell.value_infos)}
        />
      ) : reason ? (
        <Box sx={{ "& p": { m: 0 }, color: "text.primary" }}>
          <CellMarkdown text={reason} fontSize={12} spacing={0} />
        </Box>
      ) : (
        <Typography typography="s2" color="text.disabled">
          The judge gave no reason for this score.
        </Typography>
      )}
      {canLocalize && <ErrorLocalizationSection evalOpen={cell} />}
      {canEdit && cell && status !== "running" && (
        <Stack direction="row" gap={1} sx={{ mt: 1.25 }}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            startIcon={<Iconify icon="solar:chat-line-linear" width={14} />}
            onClick={() =>
              setAddEvaluationFeeback({
                ...ev.column,
                sourceId: ev.column.source_id,
                rowData: row,
                value: cell.cell_value,
                valueInfos: cell.value_infos,
              })
            }
            sx={{ borderColor: "divider" }}
          >
            Add feedback
          </Button>
          {output?.column.origin_type === "run_prompt" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              startIcon={
                <Iconify icon="solar:magic-stick-3-linear" width={14} />
              }
              onClick={() =>
                setImprovePrompt({
                  id: output.column.id,
                  name: output.column.name,
                  originType: "run_prompt",
                  metadata: {},
                  rowData: row,
                  valueInfos: { reason: ev.reason },
                })
              }
              sx={{ borderColor: "divider" }}
            >
              Improve prompt
            </Button>
          )}
        </Stack>
      )}
    </Box>
  );
};

EvalDetail.propTypes = {
  ev: PropTypes.object.isRequired,
  row: PropTypes.object,
  output: PropTypes.object,
  canEdit: PropTypes.bool,
};

export default EvalDetail;
