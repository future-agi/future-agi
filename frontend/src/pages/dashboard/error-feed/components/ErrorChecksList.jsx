import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import StatusBadge from "src/components/status-badge";

const VISIBLE_COUNT = 5;
const VERDICT_VALUES = new Set(["passed", "failed"]);

const isFailed = (check) => /^fail/i.test(String(check.result ?? ""));

const formatScore = (score) => {
  const n = Number(score);
  return Number.isFinite(n) ? n.toFixed(2) : null;
};

function CheckRow({ check }) {
  const score = check.score == null ? null : formatScore(check.score);
  // A text verdict (not just "Passed"/"Failed") is shown on hover with the name.
  const detail =
    check.value && !VERDICT_VALUES.has(String(check.value).toLowerCase())
      ? String(check.value)
      : null;
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      data-testid="error-check-row"
      sx={{ minWidth: 0, minHeight: 24 }}
    >
      <Tooltip
        placement="left"
        title={
          <Box sx={{ wordBreak: "break-word" }}>
            {check.label}
            {detail && (
              <Box component="span" sx={{ display: "block", opacity: 0.8 }}>
                {detail}
              </Box>
            )}
          </Box>
        }
      >
        <Typography
          typography="s1"
          color="text.primary"
          noWrap
          sx={{ flex: 1, minWidth: 0 }}
        >
          {check.label}
        </Typography>
      </Tooltip>
      {score && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
        >
          {score}
        </Typography>
      )}
      <StatusBadge status={check.result} size="sm" sx={{ flexShrink: 0 }} />
    </Stack>
  );
}
CheckRow.propTypes = { check: PropTypes.object.isRequired };

export default function ErrorChecksList({ checks }) {
  const [expanded, setExpanded] = useState(false);
  // Failed checks first so the short list shows what needs attention.
  const ordered = [
    ...checks.filter(isFailed),
    ...checks.filter((c) => !isFailed(c)),
  ];
  const shown = expanded ? ordered : ordered.slice(0, VISIBLE_COUNT);
  const hiddenCount = ordered.length - VISIBLE_COUNT;

  return (
    <Stack gap={0.25} sx={{ minWidth: 0 }}>
      {shown.map((check) => (
        <CheckRow key={check.label} check={check} />
      ))}
      {hiddenCount > 0 && (
        <Button
          size="small"
          variant="text"
          color="inherit"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          sx={{
            alignSelf: "flex-start",
            minWidth: 0,
            px: 0.5,
            ml: -0.5,
            color: "text.secondary",
          }}
        >
          {expanded ? "Show less" : `Show all (${ordered.length})`}
        </Button>
      )}
    </Stack>
  );
}
ErrorChecksList.propTypes = {
  checks: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      result: PropTypes.string,
      score: PropTypes.number,
      value: PropTypes.string,
    }),
  ).isRequired,
};
