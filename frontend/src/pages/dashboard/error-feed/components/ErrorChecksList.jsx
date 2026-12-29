import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography, useTheme } from "@mui/material";
import { runStatusOf, statusColors } from "src/utils/runStatus";

const ROW_HEIGHT = 24;
const VISIBLE_ROWS = 14;
const VERDICT_VALUES = new Set(["passed", "failed"]);

// Bucket by the same verdict the row dot shows, so the counts and dots agree.
const roleOf = (check) => runStatusOf(check.result).role;

const formatScore = (score) => {
  const n = Number(score);
  return Number.isFinite(n) ? n.toFixed(2) : null;
};

function CheckRow({ check }) {
  const theme = useTheme();
  const meta = runStatusOf(check.result);
  const dotColor = statusColors(theme, meta.role).solid;
  const score = check.score == null ? null : formatScore(check.score);
  // A text result (not just "Passed"/"Failed"), e.g. "2 / 10" or "ERROR".
  // Shown on the row where the score goes when there is no score, shortened
  // if long; the full text is also in the tooltip.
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
      data-status={meta.label}
      sx={{ minWidth: 0, minHeight: ROW_HEIGHT }}
    >
      <Box
        component="span"
        role="img"
        aria-label={meta.label}
        sx={{
          width: 6,
          height: 6,
          borderRadius: "50%",
          flexShrink: 0,
          bgcolor: dotColor,
        }}
      />
      <Tooltip
        placement="left"
        title={
          <Box sx={{ wordBreak: "break-word" }}>
            {check.label}
            {detail && (
              <Box component="span" sx={{ display: "block" }}>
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
      {score ? (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
        >
          {score}
        </Typography>
      ) : (
        detail && (
          <Typography
            typography="s3"
            color="text.secondary"
            noWrap
            data-testid="error-check-detail"
            sx={{ flexShrink: 1, minWidth: 0, maxWidth: "45%" }}
          >
            {detail}
          </Typography>
        )
      )}
    </Stack>
  );
}
CheckRow.propTypes = { check: PropTypes.object.isRequired };

export default function ErrorChecksList({ checks }) {
  const theme = useTheme();

  const failed = checks.filter((c) => roleOf(c) === "danger");
  const passed = checks.filter((c) => roleOf(c) === "success");
  // No pass/fail verdict (e.g. a label-only eval): never counted as passed.
  const unscored = checks.filter(
    (c) => roleOf(c) !== "danger" && roleOf(c) !== "success",
  );
  const rest = [
    passed.length > 0 && `${passed.length} passed`,
    unscored.length > 0 && `${unscored.length} unscored`,
  ]
    .filter(Boolean)
    .join(" · ");

  return (
    // One box holds the heading, the counts, the bar and every check, failed
    // first. Only the list scrolls, so the heading and counts stay in view.
    <Box
      data-testid="error-checks"
      sx={{
        minWidth: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "6px",
        overflow: "hidden",
      }}
    >
      <Stack gap={0.75} sx={{ px: 1.25, pt: 1, pb: 1 }}>
        <Stack
          direction="row"
          alignItems="baseline"
          justifyContent="space-between"
          gap={1}
        >
          <Typography
            sx={{
              fontSize: "10px",
              fontWeight: 600,
              color: "text.tertiary",
              letterSpacing: "0.01em",
            }}
          >
            Checks
          </Typography>
          <Typography typography="s3" color="text.secondary" noWrap>
            {failed.length > 0 ? (
              <>
                <Box component="span" sx={{ color: "status.danger.fg" }}>
                  {failed.length} failed
                </Box>
                {rest && ` · ${rest}`}
              </>
            ) : unscored.length === 0 ? (
              `All ${passed.length} passed`
            ) : (
              rest
            )}
          </Typography>
        </Stack>
        <Box
          aria-hidden="true"
          data-testid="error-checks-bar"
          sx={{
            display: "flex",
            height: 4,
            borderRadius: "2px",
            overflow: "hidden",
          }}
        >
          {failed.length > 0 && (
            <Box
              data-segment="failed"
              sx={{
                flex: failed.length,
                bgcolor: statusColors(theme, "danger").solid,
              }}
            />
          )}
          {passed.length > 0 && (
            <Box
              data-segment="passed"
              sx={{
                flex: passed.length,
                bgcolor: statusColors(theme, "success").solid,
                opacity: 0.35,
              }}
            />
          )}
          {unscored.length > 0 && (
            <Box
              data-segment="unscored"
              sx={{
                flex: unscored.length,
                bgcolor: statusColors(theme, "neutral").solid,
                opacity: 0.35,
              }}
            />
          )}
        </Box>
      </Stack>
      <Box
        data-testid="error-checks-scroll"
        sx={{
          minWidth: 0,
          maxHeight: ROW_HEIGHT * VISIBLE_ROWS + 8,
          overflowY: "auto",
          overflowX: "hidden",
          borderTop: "1px solid",
          borderColor: "divider",
          px: 1.25,
          py: 0.5,
        }}
      >
        {[...failed, ...passed, ...unscored].map((check) => (
          <CheckRow key={check.label} check={check} />
        ))}
      </Box>
    </Box>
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
