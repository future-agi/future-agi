import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import SideDrawer from "src/components/side-drawer";
import Iconify from "src/components/iconify";
import { useTranscript } from "../api/topicSessionsApi";
import { attrName, valueLabel } from "./mapScale";
import { formatDay } from "./mapLayers";

// A dot read in full over the map, with its group's panel left open
// behind: its group and how it ended, its day and recorded values, then
// the conversation itself (its summary when no transcript is kept). A dot
// with a topic offers that topic's page.

const OUTCOME_TONE = {
  resolved: "success",
  partial: "default",
  escalated: "warning",
  unresolved: "error",
};

export default function MapTranscript({
  projectId,
  lens,
  point,
  group,
  meta,
  onClose,
  onOpenTopic,
}) {
  const query = useTranscript(projectId, point.id, lens);
  const labels = meta.outcome_labels ?? {};
  const one = meta.unit_label?.one ?? "session";
  const title = `${one.charAt(0).toUpperCase()}${one.slice(1)}`;
  const turns = query.data?.turns ?? [];
  const topic = query.data?.topic ?? null;
  const attrs = Object.entries(point.attrs ?? {});
  return (
    <SideDrawer
      open
      onClose={onClose}
      PaperProps={{ "aria-label": `${title} on the map`, sx: { p: 2.5 } }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 1.5 }}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography component="h2" variant="m1">
            {title}
          </Typography>
          <Typography variant="s1" color="text.secondary">
            {group.topic.name}
          </Typography>
        </Box>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={18} />
        </IconButton>
      </Stack>
      <Stack direction="row" flexWrap="wrap" gap={0.75} sx={{ mb: 2 }}>
        {point.outcome !== "unclear" && (
          <Chip
            size="small"
            color={OUTCOME_TONE[point.outcome] ?? "default"}
            label={labels[point.outcome] ?? point.outcome}
          />
        )}
        {point.day && (
          <Chip size="small" variant="outlined" label={formatDay(point.day)} />
        )}
        {attrs.map(([key, value]) => (
          <Chip
            key={key}
            size="small"
            variant="outlined"
            label={`${attrName(key)}: ${valueLabel(key, value)}`}
          />
        ))}
      </Stack>
      {point.label && (
        <Box
          sx={{
            p: 1.5,
            mb: 2,
            borderLeft: "2px solid",
            borderColor: "divider",
            bgcolor: "action.hover",
          }}
        >
          <Typography variant="s1">{point.label}</Typography>
        </Box>
      )}
      {query.isLoading ? (
        <Skeleton height={120} />
      ) : turns.length > 0 ? (
        <Stack gap={1.5}>
          {turns.map((turn) => (
            <Box
              key={turn.index}
              sx={{
                p: 1.5,
                borderRadius: 1,
                bgcolor: turn.broke ? "status.warning.bg" : "action.hover",
              }}
            >
              <Typography variant="s1" sx={{ fontWeight: 600 }}>
                {turn.tool?.name || turn.role}
              </Typography>
              <Typography
                component="div"
                variant="s1"
                sx={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}
              >
                {turn.text}
              </Typography>
            </Box>
          ))}
        </Stack>
      ) : (
        <Typography variant="s1" color="text.secondary">
          No retained transcript
        </Typography>
      )}
      {topic?.id && onOpenTopic && (
        <Stack direction="row" justifyContent="flex-end" sx={{ mt: "auto" }}>
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => onOpenTopic(topic, point.id)}
          >
            Open {topic.name || "topic"}
          </Button>
        </Stack>
      )}
    </SideDrawer>
  );
}

MapTranscript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string,
  point: PropTypes.object.isRequired,
  group: PropTypes.object.isRequired,
  meta: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func,
};
