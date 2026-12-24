import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Stack,
  Typography,
} from "@mui/material";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { errorMessage } from "../../api/configApi";
import OutcomeBar from "../../OutcomeBars";
import CustomizeDrawer from "./CustomizeDrawer";
import { suggestSplit } from "./customizeApi";
import { InfoTip } from "./customizeParts";

// Split with AI: Topics reads the topic's units and suggests smaller topics,
// each with how many units it holds, its share and how they ended. Accept
// split replaces the topic with them; they fill in as units are re-sorted.
// The suggestion is read once per opening (the server keeps it an hour).

const MAX_PARTS = 6;
// The suggestion counts, and the split re-sorts, the topic's last 30 days.
const SPLIT_DAYS = 30;
const tabular = { fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" };

export default function SplitDrawer({
  projectId,
  topic,
  lensName,
  units,
  labels,
  onSplit,
  onClose,
}) {
  const [state, setState] = useState({ loading: true });
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState(false);
  useEffect(() => {
    let live = true;
    setState({ loading: true });
    suggestSplit({ projectId, topicId: topic.id })
      .then((result) => {
        if (live)
          setState({
            parts: result?.suggestions ?? [],
            total: Number.isFinite(result?.total) ? result.total : null,
          });
      })
      .catch((error) => {
        if (live)
          setState({
            error: errorMessage(
              error,
              "Topics could not suggest a split right now.",
            ),
          });
      });
    return () => {
      live = false;
    };
  }, [projectId, topic.id, attempt]);
  const parts = (state.parts ?? []).slice(0, MAX_PARTS);
  const max = Math.max(1, ...parts.map((p) => p.sessions ?? 0));
  const ok = parts.length >= 2;
  // The heading's count is what the parts' shares are of: the topic's last
  // 30 days once the suggestion says so, not the page's own window (no
  // count while it reads, so the figure doesn't change under the reader).
  let subtitle = `${lensName} · ${formatCount(topic.sessions ?? 0)} ${units.many}`;
  if (state.loading) subtitle = lensName;
  else if (Number.isFinite(state.total))
    subtitle = `${lensName} · ${formatCount(state.total)} ${units.many} in ${SPLIT_DAYS} days`;
  const accept = async () => {
    if (!ok || pending) return;
    setPending(true);
    const done = await onSplit(
      parts.map((part) => ({
        name: part.name,
        unit_ids: part.unit_ids_sample ?? [],
      })),
    );
    setPending(false);
    if (done) onClose();
  };
  let body;
  if (state.loading)
    body = (
      <Stack gap={1} role="status">
        <Typography variant="s1">
          {`Reading the last ${SPLIT_DAYS} days of “${topic.name}”…`}
        </Typography>
        <LinearProgress aria-label="Finding smaller topics" />
      </Stack>
    );
  else if (state.error)
    body = (
      <Alert
        severity="warning"
        action={
          <Button color="inherit" onClick={() => setAttempt((n) => n + 1)}>
            Retry
          </Button>
        }
      >
        {state.error}
      </Alert>
    );
  else if (!ok)
    body = (
      <Typography variant="s1" color="text.secondary">
        Topics found no clear way to split this topic.
      </Typography>
    );
  else
    body = (
      <Box sx={{ border: 1, borderColor: "divider", borderRadius: 1, p: 1.5 }}>
        <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1.25 }}>
          <Typography variant="s1" sx={{ fontWeight: 500 }}>
            Suggested: {parts.length} topics
          </Typography>
          <InfoTip
            title={`Topics read the last ${SPLIT_DAYS} days of “${topic.name}” and found these groups; each count and share is over those days. Accepting replaces “${topic.name}” with them in ${lensName}: its ${units.many} of the last ${SPLIT_DAYS} days are re-sorted into them, which takes about 10 minutes.`}
          />
          <Box sx={{ flex: 1 }} />
          <Typography variant="s3" color="text.secondary">
            {`Last ${SPLIT_DAYS} days`}
          </Typography>
        </Stack>
        <Stack gap={1}>
          {parts.map((part) => (
            <Box
              key={part.name}
              sx={{
                display: "grid",
                gridTemplateColumns: "minmax(0,1.2fr) minmax(0,2fr) 96px",
                alignItems: "center",
                gap: 1.5,
              }}
            >
              <Typography
                variant="s1"
                noWrap
                title={part.name}
                sx={{ fontWeight: 500 }}
              >
                {part.name}
              </Typography>
              <OutcomeBar
                topic={{
                  name: part.name,
                  sessions: part.sessions ?? 0,
                  outcomes: part.outcomes ?? null,
                }}
                max={max}
                soft
                labels={labels}
                units={units}
              />
              <Typography
                variant="s1"
                color="text.secondary"
                sx={{ ...tabular, textAlign: "right" }}
              >
                {`${formatCount(part.sessions ?? 0)} · ${formatPercent(part.share ?? 0)}`}
              </Typography>
            </Box>
          ))}
        </Stack>
      </Box>
    );
  return (
    <CustomizeDrawer
      title={`Split “${topic.name}”`}
      subtitle={subtitle}
      width={640}
      onClose={onClose}
      footer={
        <>
          <Box sx={{ flex: 1 }} />
          <Button color="inherit" onClick={onClose}>
            Cancel
          </Button>
          <Button
            variant="contained"
            color="primary"
            disabled={!ok || pending}
            onClick={accept}
          >
            {pending ? "Splitting…" : "Accept split"}
          </Button>
        </>
      }
    >
      {body}
    </CustomizeDrawer>
  );
}

SplitDrawer.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    sessions: PropTypes.number,
  }).isRequired,
  lensName: PropTypes.string.isRequired,
  units: PropTypes.shape({
    one: PropTypes.string,
    many: PropTypes.string,
  }).isRequired,
  labels: PropTypes.object,
  onSplit: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
