import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { runStatusOf, statusColors } from "src/utils/runStatus";

const VISIBLE_FAILED = 5;
const VERDICT_VALUES = new Set(["passed", "failed"]);

const isFailed = (check) => /^fail/i.test(String(check.result ?? ""));

const formatScore = (score) => {
  const n = Number(score);
  return Number.isFinite(n) ? n.toFixed(2) : null;
};

function CheckRow({ check }) {
  const theme = useTheme();
  const meta = runStatusOf(check.result);
  const dotColor = statusColors(theme, meta.role).solid;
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
      data-status={meta.label}
      sx={{ minWidth: 0, minHeight: 24 }}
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
      {score && (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
        >
          {score}
        </Typography>
      )}
    </Stack>
  );
}
CheckRow.propTypes = { check: PropTypes.object.isRequired };

function ToggleButton({ children, ...props }) {
  return (
    <Button
      size="small"
      variant="text"
      color="inherit"
      sx={{ minWidth: 0, px: 0.5, ml: -0.5, color: "text.secondary" }}
      {...props}
    >
      {children}
    </Button>
  );
}
ToggleButton.propTypes = { children: PropTypes.node };

export default function ErrorChecksList({ checks }) {
  const theme = useTheme();
  const [allFailed, setAllFailed] = useState(false);
  const [showPassed, setShowPassed] = useState(false);

  const failed = checks.filter(isFailed);
  const passed = checks.filter((c) => !isFailed(c));
  const shownFailed = allFailed ? failed : failed.slice(0, VISIBLE_FAILED);
  const moreFailed = failed.length > VISIBLE_FAILED;

  return (
    <Stack gap={0.5} sx={{ minWidth: 0 }}>
      <Typography typography="s3" color="text.secondary">
        {failed.length > 0 ? (
          <>
            <Box component="span" sx={{ color: "status.danger.fg" }}>
              {failed.length} failed
            </Box>
            {passed.length > 0 && ` · ${passed.length} passed`}
          </>
        ) : (
          `All ${passed.length} passed`
        )}
      </Typography>
      <Box
        aria-hidden="true"
        sx={{
          display: "flex",
          height: 4,
          borderRadius: "2px",
          overflow: "hidden",
          mb: 0.5,
        }}
      >
        {failed.length > 0 && (
          <Box
            sx={{
              flex: failed.length,
              bgcolor: statusColors(theme, "danger").solid,
            }}
          />
        )}
        {passed.length > 0 && (
          <Box
            sx={{
              flex: passed.length,
              bgcolor: statusColors(theme, "success").solid,
              opacity: 0.35,
            }}
          />
        )}
      </Box>

      <Stack gap={0} sx={{ minWidth: 0 }}>
        {shownFailed.map((check) => (
          <CheckRow key={check.label} check={check} />
        ))}
        {showPassed &&
          passed.map((check) => <CheckRow key={check.label} check={check} />)}
      </Stack>

      {(moreFailed || passed.length > 0) && (
        <Stack direction="row" gap={1.5} alignItems="center">
          {moreFailed && (
            <ToggleButton
              aria-expanded={allFailed}
              onClick={() => setAllFailed((v) => !v)}
            >
              {allFailed ? "Show fewer" : `Show all ${failed.length} failed`}
            </ToggleButton>
          )}
          {passed.length > 0 && (
            <ToggleButton
              aria-expanded={showPassed}
              onClick={() => setShowPassed((v) => !v)}
            >
              {showPassed ? "Hide passed" : `Show ${passed.length} passed`}
            </ToggleButton>
          )}
        </Stack>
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
