import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { metric } from "../../exploreModel";

// The small pictures in Close the loop's drawers (topic.js:390-506): a
// went-wrong / went-right split, Now against another value, and the goal
// bullet. Each draws only the numbers it is given.

const clamp = (value) => Math.max(0, Math.min(1, value));
const at = (value) => `${clamp(value) * 100}%`;

function Key({ color, children }) {
  return (
    <Stack direction="row" alignItems="center" gap={0.5}>
      <Box
        aria-hidden="true"
        sx={{ width: 8, height: 8, borderRadius: "2px", bgcolor: color }}
      />
      <Typography variant="s3" color="text.secondary">
        {children}
      </Typography>
    </Stack>
  );
}
Key.propTypes = {
  color: PropTypes.string.isRequired,
  children: PropTypes.node,
};

/**
 * "250 rows": a bar split into what went wrong and what went right, and,
 * where some can't be told, those apart in a plain tone.
 */
export function SplitBar({
  label,
  fail,
  pass,
  unclear = 0,
  failLabel = "Fail",
  passLabel = "Pass",
  action = null,
}) {
  const total = fail + pass + unclear;
  const share = (n) => at(total ? n / total : 0);
  const said = [
    `${failLabel} ${formatCount(fail)}`,
    `${passLabel} ${formatCount(pass)}`,
    ...(unclear ? [`Unclear ${formatCount(unclear)}`] : []),
  ].join(", ");
  return (
    <Box data-testid="split-bar">
      <Typography variant="s1" fontWeight={500} sx={{ mb: 0.75 }}>
        {label}
      </Typography>
      <Box
        role="img"
        aria-label={said}
        sx={{ display: "flex", gap: 0.25, height: 10 }}
      >
        {[
          [fail, "status.danger.solid"],
          [pass, "status.success.solid"],
          [unclear, "divider"],
        ].map(
          ([n, color]) =>
            n > 0 && (
              <Box
                key={color}
                sx={{ width: share(n), bgcolor: color, borderRadius: "2px" }}
              />
            ),
        )}
      </Box>
      <Stack direction="row" alignItems="center" gap={1.5} sx={{ mt: 0.75 }}>
        <Key color="status.danger.solid">
          {failLabel} {formatCount(fail)}
        </Key>
        <Key color="status.success.solid">
          {passLabel} {formatCount(pass)}
        </Key>
        {unclear > 0 && (
          <Key color="divider">Unclear {formatCount(unclear)}</Key>
        )}
        {action && <Box sx={{ ml: "auto" }}>{action}</Box>}
      </Stack>
    </Box>
  );
}
SplitBar.propTypes = {
  label: PropTypes.node.isRequired,
  fail: PropTypes.number.isRequired,
  pass: PropTypes.number.isRequired,
  unclear: PropTypes.number,
  failLabel: PropTypes.string,
  passLabel: PropTypes.string,
  action: PropTypes.node,
};

/** "Now" against another value ("Routed"), each a bar to the same scale. */
export function CompareBars({ label, rows, unit }) {
  const max = Math.max(...rows.map((row) => row.value), 0) || 1;
  return (
    <Box data-testid="compare-bars">
      <Typography variant="s1" fontWeight={500} sx={{ mb: 1 }}>
        {label}
      </Typography>
      <Stack spacing={0.75}>
        {rows.map((row) => (
          <Box
            key={row.label}
            sx={{
              display: "grid",
              gridTemplateColumns: "88px minmax(0,1fr) auto",
              alignItems: "center",
              gap: 1,
            }}
          >
            <Typography variant="s1" color="text.secondary">
              {row.label}
            </Typography>
            <Box
              sx={{ height: 10, bgcolor: "action.hover", borderRadius: "2px" }}
            >
              <Box
                sx={{
                  width: at(row.value / max),
                  height: "100%",
                  borderRadius: "2px",
                  bgcolor:
                    row.tone === "good" ? "status.success.solid" : "divider",
                }}
              />
            </Box>
            <Typography
              variant="s1"
              sx={{ fontVariantNumeric: "tabular-nums", textAlign: "right" }}
            >
              {metric(row.value, unit)}
            </Typography>
          </Box>
        ))}
      </Stack>
    </Box>
  );
}
CompareBars.propTypes = {
  label: PropTypes.node.isRequired,
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.number.isRequired,
      tone: PropTypes.oneOf(["good", "plain"]),
    }),
  ).isRequired,
  unit: PropTypes.string.isRequired,
};

const AXIS = [0, 0.25, 0.5, 0.75, 1];

/**
 * The bullet: the rate now on a 0-100% track, red under the goal and green
 * at or over it, with the goal as a dashed line labelled above it. A goal
 * is always better than today, so a topic doing well (`behind` false) is
 * under one too: its bar takes the data colour. An alert's own line, which a
 * person may have set elsewhere than the goal, is named "Alert at".
 */
export function GoalBullet({
  now,
  goal,
  behind,
  label = "Resolution",
  goalLabel = "Goal",
}) {
  const hasGoal = Number.isFinite(goal);
  const below = hasGoal && now < goal;
  const tone = behind === false ? "primary.main" : "status.danger.solid";
  return (
    <Box data-testid="goal-bullet">
      <Box
        role="img"
        aria-label={`${label} now ${metric(now, "pct")}${hasGoal ? `, ${goalLabel.toLowerCase()} ${metric(goal, "pct")}` : ""}`}
        sx={{ position: "relative", height: 36, mt: 1 }}
      >
        <Box
          sx={{
            position: "absolute",
            left: 0,
            right: 0,
            top: 12,
            height: 12,
            borderRadius: "2px",
            bgcolor: "action.hover",
          }}
        />
        <Box
          sx={{
            position: "absolute",
            left: 0,
            top: 12,
            height: 12,
            width: at(now),
            borderRadius: "2px 0 0 2px",
            bgcolor: below ? tone : "status.success.solid",
          }}
        />
        {hasGoal && (
          <>
            <Box
              sx={{
                position: "absolute",
                top: 6,
                height: 24,
                left: at(goal),
                borderLeft: "2px dashed",
                borderColor: "text.secondary",
              }}
            />
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{
                position: "absolute",
                top: -8,
                left: at(goal),
                // Beside its line near an end, so a phone's edge cuts none.
                transform:
                  goal > 0.9
                    ? "translateX(-100%)"
                    : goal < 0.1
                      ? "none"
                      : "translateX(-50%)",
                whiteSpace: "nowrap",
              }}
            >
              {goalLabel} {metric(goal, "pct")}
            </Typography>
          </>
        )}
      </Box>
      <Box aria-hidden="true" sx={{ position: "relative", height: 14 }}>
        {AXIS.map((tick, i) => (
          <Typography
            key={tick}
            variant="s3"
            color="text.tertiary"
            sx={{
              position: "absolute",
              left: at(tick),
              transform:
                i === 0
                  ? "none"
                  : i === AXIS.length - 1
                    ? "translateX(-100%)"
                    : "translateX(-50%)",
            }}
          >
            {metric(tick, "pct")}
          </Typography>
        ))}
      </Box>
    </Box>
  );
}
GoalBullet.propTypes = {
  now: PropTypes.number.isRequired,
  goal: PropTypes.number,
  behind: PropTypes.bool,
  label: PropTypes.string,
  goalLabel: PropTypes.string,
};
