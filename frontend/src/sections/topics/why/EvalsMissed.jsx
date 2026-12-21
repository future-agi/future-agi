import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useLiveRead } from "src/sections/topics/explore/live/liveApi";
import {
  createEvalPath,
  evalsMissedModel,
  evalsMissedParams,
  seededPasses,
} from "./evalsMissed";

// The button's tooltip: what the drafted eval is seeded with.
function createTip(explanation) {
  const seed = seededPasses(explanation);
  if (!seed) {
    return "Opens the topic's Create eval step, to check every session for this";
  }
  return `Drafts an eval on the topic's sessions, seeded with the changed line: "${seed}". Review it before it runs.`;
}

// Under What caused how much, when the topic's eval did not notice what
// users lost: "Evals missed it · Task completion 88% → 87%", the tooltip
// saying only resolution caught it, and Create eval, which opens the
// topic's Create eval step. Mounted only for an explanation
// evalsMissedParams reads; nothing while the read loads, fails or finds the
// eval moving with users.

export default function EvalsMissed({ explanation }) {
  const params = evalsMissedParams(explanation);
  const read = useLiveRead("explore", params ?? {}, Boolean(params));
  const model =
    params && read.isSuccess ? evalsMissedModel(explanation, read.data) : null;
  if (!model) return null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      data-testid="why-evals-missed"
      sx={{
        mt: 2,
        px: 1.5,
        py: 1,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
      }}
    >
      <Iconify
        icon="solar:checklist-linear"
        width={14}
        aria-hidden
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
      <Tooltip title={model.tip} describeChild arrow>
        <Typography
          variant="s1"
          tabIndex={0}
          noWrap
          sx={{ flex: 1, minWidth: 0 }}
        >
          <Box component="span" sx={{ fontWeight: 600 }}>
            Evals missed it
          </Box>
          {` · ${model.label}`}
        </Typography>
      </Tooltip>
      <Typography
        variant="s1"
        data-testid="why-evals-missed-values"
        sx={{
          color: "text.secondary",
          fontVariantNumeric: "tabular-nums",
          flexShrink: 0,
        }}
      >
        {`${model.before}% → ${model.after}%`}
      </Typography>
      <Tooltip title={createTip(explanation)} describeChild>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          component={RouterLink}
          to={createEvalPath(explanation)}
          sx={{ flexShrink: 0 }}
        >
          Create eval
        </Button>
      </Tooltip>
    </Stack>
  );
}

EvalsMissed.propTypes = {
  /** The explanation: `{ project_id, request, result }`. */
  explanation: PropTypes.object.isRequired,
};
