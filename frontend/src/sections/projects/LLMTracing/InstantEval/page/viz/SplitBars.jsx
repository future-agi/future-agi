import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { answerText } from "../../instantEvalAnswers";
import { unitMeta } from "../../instantEvalUnits";
import { answerColor } from "../../results/answerColors";
import { OTHER_SIDE, firstIsWorse, splitModel, splitTitle } from "./askSplit";

// The answers of a run asked from a change explanation, in two (see
// askSplit.js): one bar per side for one answer's share. Which answer is
// worse depends on the question, so the first bar turns red only when the
// split names the bad answer (`bad`) and that side reads worse; otherwise
// neither bar carries a good or bad colour.

const percent = (share) =>
  share === null
    ? "–"
    : `${(share * 100).toLocaleString("en-US", { maximumFractionDigits: 1 })}%`;

function Info({ title, label }) {
  return (
    <Tooltip title={title} describeChild arrow>
      <IconButton
        size="small"
        aria-label={label}
        sx={{ color: "text.tertiary" }}
      >
        <Iconify icon="solar:info-circle-linear" width={14} />
      </IconButton>
    </Tooltip>
  );
}

Info.propTypes = {
  title: PropTypes.node.isRequired,
  label: PropTypes.string.isRequired,
};

function Bar({ label, share, color, value, worse = false }) {
  return (
    <Box
      data-testid="ask-split-row"
      data-worse={worse ? "true" : undefined}
      sx={{
        display: "grid",
        gridTemplateColumns: "minmax(120px, 200px) minmax(0, 1fr) 96px",
        alignItems: "center",
        gap: 1.5,
        mt: 1,
      }}
    >
      <Typography variant="s1" noWrap title={label}>
        {label}
      </Typography>
      <Box
        sx={{
          height: 12,
          bgcolor: "action.hover",
          borderRadius: 0.5,
          overflow: "hidden",
        }}
      >
        <Box
          data-testid="ask-split-bar"
          sx={{
            height: "100%",
            width: `${Math.max(0, Math.min(1, share ?? 0)) * 100}%`,
            bgcolor: color,
          }}
        />
      </Box>
      <Typography
        variant="s1"
        sx={{
          textAlign: "right",
          fontWeight: 600,
          fontVariantNumeric: "tabular-nums",
        }}
      >
        {value}
      </Typography>
    </Box>
  );
}

Bar.propTypes = {
  label: PropTypes.string.isRequired,
  share: PropTypes.number,
  color: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  worse: PropTypes.bool,
};

export default function SplitBars({ split, question, by, label, unit, bad }) {
  const theme = useTheme();
  const model = splitModel(split, question);
  if (!model) return null;
  const title = splitTitle(by, label);
  if (model.state !== "bars") {
    const unavailable = model.state === "unavailable";
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={0.5}
        data-testid="ask-split"
      >
        <Typography variant="s1" color="text.secondary">
          {unavailable
            ? `${title} unavailable`
            : `${title} · nothing to compare`}
        </Typography>
        <Info
          label="About this split"
          title={
            unavailable
              ? "This split can't be read for this run."
              : "Every answered row is on one side of the split."
          }
        />
      </Stack>
    );
  }
  const meta = unitMeta(unit);
  const first = by === "window" ? `From ${label}` : `${label} ${meta.plural}`;
  const other = by === "window" ? `Before ${label}` : OTHER_SIDE[by];
  const word = answerText(model.answer);
  const counted = (side) =>
    `${side.n.toLocaleString()} ${side.n === 1 ? meta.noun : meta.plural}`;
  const worse = firstIsWorse(model, bad);
  return (
    <Box component="section" aria-label={title} data-testid="ask-split">
      <Stack direction="row" alignItems="center" gap={0.5}>
        <Typography variant="m3" component="h2">
          {title}
        </Typography>
        <Info
          label="About this split"
          title={`${first}: ${counted(model.with)} · ${other}: ${counted(model.without)}`}
        />
      </Stack>
      <Bar
        label={first}
        share={model.with.share}
        color={
          worse
            ? theme.palette.status.danger.solid
            : answerColor(question, model.answer, theme)
        }
        worse={worse}
        value={`${percent(model.with.share)} ${word}`}
      />
      <Bar
        label={other}
        share={model.without.share}
        color="text.tertiary"
        value={`${percent(model.without.share)} ${word}`}
      />
    </Box>
  );
}

SplitBars.propTypes = {
  /** The summary's `split`: {by, value, at, available, with, without}. */
  split: PropTypes.object,
  /** The question in focus: {configId, answerType, labels}. */
  question: PropTypes.object,
  by: PropTypes.oneOf(["prompt_version", "model", "window"]).isRequired,
  /** The first side's name: the version or model, or the change's day. */
  label: PropTypes.string.isRequired,
  unit: PropTypes.string.isRequired,
  /** The answer that is bad for this question, when the split names one. */
  bad: PropTypes.string,
};
