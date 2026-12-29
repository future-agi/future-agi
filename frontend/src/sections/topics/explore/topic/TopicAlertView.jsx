import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import { useTopicAlerts } from "../api/alertsApi";
import { metric } from "../exploreModel";
import {
  COUNT_KIND,
  LEVEL_KINDS,
  dailyCount,
  quietAlert,
  reaches,
} from "./loop/loopModel";
import {
  alertMeasureLabel,
  alertStatus,
  alertWhen,
  leadAlert,
} from "./topicPageModel";

// The topic's alert, read-only, opened from its "Alert on" chip: a bullet
// chart of the measure now against the alert's line (a count: both in
// numbers), then Topic, When,
// Send to and Status ("On · hourly"), with Edit alert.

// Now against the alert's line, on a 0-100% bar.
function Bullet({ now, line, label }) {
  if (!Number.isFinite(now)) return null;
  const below = Number.isFinite(line) && now < line;
  return (
    <Stack gap={0.75} data-testid="alert-bullet">
      <Stack direction="row" justifyContent="space-between">
        <Typography variant="s1" color="text.secondary">
          {label} now
        </Typography>
        <Typography variant="s1" sx={{ fontWeight: 600 }}>
          {metric(now, "pct")}
          {Number.isFinite(line) ? ` · alert at ${metric(line, "pct")}` : ""}
        </Typography>
      </Stack>
      <Box
        sx={{
          position: "relative",
          height: 10,
          borderRadius: "3px",
          bgcolor: "action.hover",
        }}
      >
        <Box
          sx={{
            width: `${Math.max(0, Math.min(1, now)) * 100}%`,
            height: "100%",
            borderRadius: "3px",
            bgcolor: below ? "error.main" : "primary.main",
          }}
        />
        {Number.isFinite(line) && (
          <Box
            sx={{
              position: "absolute",
              top: -3,
              bottom: -3,
              left: `${Math.max(0, Math.min(1, line)) * 100}%`,
              borderLeft: "2px solid",
              borderColor: "text.primary",
            }}
          />
        )}
      </Box>
    </Stack>
  );
}
Bullet.propTypes = {
  now: PropTypes.number,
  line: PropTypes.number,
  label: PropTypes.string,
};

// A count has no 0-100% to be drawn on: its number and the alert's line.
function CountNow({ now, line, units }) {
  if (!Number.isFinite(now)) return null;
  return (
    <Stack
      direction="row"
      justifyContent="space-between"
      data-testid="alert-count"
    >
      <Typography variant="s1" color="text.secondary">
        Now
      </Typography>
      <Typography variant="s1" sx={{ fontWeight: 600 }}>
        {`${dailyCount(now)} ${units} a day`}
        {Number.isFinite(line) ? ` · alert under ${dailyCount(line)}` : ""}
      </Typography>
    </Stack>
  );
}
CountNow.propTypes = {
  now: PropTypes.number,
  line: PropTypes.number,
  units: PropTypes.string,
};

export default function TopicAlertView({
  projectId,
  topic,
  lensName,
  measure = null,
  measureLabel = "Resolution rate",
  now,
  units = "sessions",
  onEdit,
  onClose,
}) {
  const query = useTopicAlerts(projectId, topic.id);
  const alerts = query.data?.alerts ?? [];
  const lead = leadAlert(alerts, measure);
  // As Close the loop says it of the same alert.
  const quiet = quietAlert(lead, { many: units });
  const counts = lead?.kind === COUNT_KIND;
  const level = LEVEL_KINDS.has(lead?.kind);
  const line = level ? lead.threshold : null;
  // The alert says what it watches: on a falls-short topic read by Ended
  // badly, an alert on the resolution rate is named and read as that.
  const own = lead?.measure && measure && lead.measure !== measure;
  const label = own
    ? alertMeasureLabel(lead.measure) || measureLabel
    : measureLabel;
  // An alert on the resolution rate reads it over the page's own window,
  // as the alert editor does (resolved of the topic's sessions), not the
  // monitor's last check, which covers another span.
  const resolved = topic.outcomes?.resolved;
  const pageRate =
    Number.isFinite(resolved) && topic.sessions > 0
      ? resolved / topic.sessions
      : undefined;
  let nowValue = now;
  if (own && lead.measure === "resolution_rate" && pageRate !== undefined)
    nowValue = pageRate;
  else if (own)
    // Of a growth or a drop the check keeps how much, which is no rate.
    nowValue =
      level && Number.isFinite(lead.last_value) ? lead.last_value : undefined;
  const when = alerts
    .map((alert) =>
      alertWhen(
        alert,
        alert.measure && measure && alert.measure !== measure
          ? alertMeasureLabel(alert.measure) || measureLabel
          : measureLabel,
        units,
      ),
    )
    .filter(Boolean)
    .join(" or ");
  const sendTo = [
    lead?.send_to?.slack ? "Slack" : null,
    ...(lead?.send_to?.emails ?? []),
  ]
    .filter(Boolean)
    .join(", ");
  const rows = [
    ["Topic", `${topic.name}${lensName ? ` (${lensName})` : ""}`],
    ["When", when || "–"],
    ["Send to", sendTo || (lead && !reaches(lead) ? "Nobody" : "–")],
    ["Status", quiet ? `On · ${quiet.state}` : lead ? alertStatus(lead) : "–"],
  ];
  const title = `Alert: ${topic.name}`;
  return (
    <SideDrawer
      open
      onClose={onClose}
      PaperProps={{ "aria-label": title, sx: { p: 2.5 } }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 2 }}>
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Typography component="h2" variant="m2">
            {title}
          </Typography>
          <Typography variant="s1" color="text.secondary">
            In Alerts
          </Typography>
        </Stack>
        <Button color="inherit" size="small" onClick={onClose}>
          Close
        </Button>
      </Stack>
      {query.isLoading ? (
        <Skeleton variant="rounded" height={120} />
      ) : (
        <Stack gap={2}>
          {counts ? (
            <CountNow
              now={lead.last_value}
              line={lead.threshold}
              units={units}
            />
          ) : (
            <Bullet now={nowValue} line={line} label={label} />
          )}
          <Box
            component="dl"
            sx={{
              m: 0,
              display: "grid",
              gridTemplateColumns: "auto 1fr",
              columnGap: 2,
              rowGap: 1,
            }}
          >
            {rows.map(([key, value]) => (
              <React.Fragment key={key}>
                <Typography component="dt" variant="s1" color="text.secondary">
                  {key}
                </Typography>
                <Typography component="dd" variant="s1" sx={{ m: 0 }}>
                  {value}
                </Typography>
              </React.Fragment>
            ))}
          </Box>
          {quiet && (
            <Typography variant="s1" color="text.secondary">
              {quiet.words}
            </Typography>
          )}
        </Stack>
      )}
      <Stack
        direction="row"
        justifyContent="flex-end"
        gap={1}
        sx={{ mt: "auto", pt: 2 }}
      >
        {onEdit && (
          <Button
            variant="outlined"
            color="inherit"
            onClick={() => onEdit(lead)}
          >
            Edit alert
          </Button>
        )}
      </Stack>
    </SideDrawer>
  );
}
TopicAlertView.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lensName: PropTypes.string,
  // The page's measure id and name; an alert on another measure says its own.
  measure: PropTypes.string,
  measureLabel: PropTypes.string,
  // The page's measure now, as a fraction.
  now: PropTypes.number,
  units: PropTypes.string,
  // Called with the alert the view leads with.
  onEdit: PropTypes.func,
  onClose: PropTypes.func.isRequired,
};
