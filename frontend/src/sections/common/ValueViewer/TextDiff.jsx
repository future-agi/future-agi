import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import SvgColor from "src/components/svg-color";
import GenerateDiffText from "src/sections/common/GenerateDiffText";
import JsonDiff from "src/sections/common/Values/JsonDiffView";
import { isJsonPair } from "src/sections/common/Values/jsonDiff";
import { diffLines } from "./diffSegments";

/**
 * The toolbar's `Missing Text` / `New Text` legend
 * (ExperimentBarDataRightSection), for places that show a TextDiff.
 */
const LEGEND = {
  text: [
    { label: "Missing Text", color: "status.danger.fg" },
    { label: "New Text", color: "status.success.fg" },
  ],
  // A change list (Save version): what happened to a value, in plain words.
  changes: [
    { label: "Added", color: "status.success.fg" },
    { label: "Changed", color: "status.info.fg" },
    { label: "Removed", color: "status.danger.fg" },
  ],
};

export const TextDiffLegend = ({ variant = "text" }) => (
  <Stack direction="row" alignItems="center" gap={1.5} flexWrap="wrap">
    {LEGEND[variant].map(({ label, color }) => (
      <Stack key={label} direction="row" alignItems="center" gap={0.5}>
        <SvgColor
          src="/icons/datasets/diff_pencil.svg"
          sx={{ height: "16px", width: "16px", color }}
        />
        <Typography
          variant="s3"
          color="text.primary"
          fontWeight="fontWeightRegular"
        >
          {label}
        </Typography>
      </Stack>
    ))}
  </Stack>
);

TextDiffLegend.propTypes = { variant: PropTypes.oneOf(["text", "changes"]) };

/**
 * TextDiff — word or JSON diff of two values, rendered through the grid's
 * existing GenerateDiffText (the `--diff-*` colours). One diff renderer
 * in the app. R2 (L6): when both sides are JSON objects / lists (or JSON
 * text) it renders JsonDiff (by path, ignore paths, `Text` = this diff).
 *
 * Props (frozen):
 * @param {*} props.from  old value (removed text in red)
 * @param {*} props.to    new value (added text in green)
 * @param {"words"|"json"} [props.kind="words"]
 */
const TextDiff = ({ from, to, kind = "words" }) => {
  // R2 (P6, L6): two JSON objects / lists (or JSON text of them) diff by
  // path; `Text` in its header shows this line diff.
  const json = useMemo(() => isJsonPair(from, to), [from, to]);
  const lines = useMemo(
    () => (json ? [] : diffLines(from, to, kind)),
    [from, to, kind, json],
  );
  if (json) return <JsonDiff from={from} to={to} textKind={kind} />;
  return (
    <Box
      sx={{
        "& p": { m: 0 },
        ...(kind === "json" && {
          "& p, & span": {
            fontFamily: "ui-monospace, SFMono-Regular, Menlo, monospace",
          },
        }),
      }}
    >
      {lines.map((segments, i) =>
        segments.length ? (
          <GenerateDiffText key={i} cellText={segments} />
        ) : (
          <Box key={i} sx={{ height: 18 }} />
        ),
      )}
    </Box>
  );
};

TextDiff.propTypes = {
  from: PropTypes.any,
  to: PropTypes.any,
  kind: PropTypes.oneOf(["words", "json"]),
};

export default TextDiff;
