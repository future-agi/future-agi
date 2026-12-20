import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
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
import ErrorState from "src/components/error-state";
import { useTranscript } from "../api/topicSessionsApi";
import { attrName, valueLabel } from "./mapScale";
import { formatDay } from "./mapLayers";

// A dot read in full over the map, with its group's panel left open
// behind: its summary, the topic it is sorted into, how it ended, its day
// and recorded values, then the conversation itself. A dot with a topic
// offers that topic's page, and the conversation opens in Observe.

const OUTCOME_TONE = {
  resolved: "success",
  partial: "default",
  escalated: "warning",
  unresolved: "error",
};
const HEADING = { fontWeight: 600, mb: 0.5 };
// A conversation whose text is stored but can't be read in full
// (`content_unavailable`): it says so and shows no part of it, only what
// its reading quoted.
const UNAVAILABLE_TEXT = "This conversation's text can't be shown.";

// A section of the drawer: its heading on a line of its own.
function Section({ title, children }) {
  return (
    <Box>
      <Typography component="h3" variant="s1" sx={HEADING}>
        {title}
      </Typography>
      {children}
    </Box>
  );
}

Section.propTypes = {
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

// A sentence as the drawer prints it: capitalised, with a full stop.
const sentence = (text) => {
  const value = String(text ?? "").trim();
  if (!value) return "";
  const capital = `${value.charAt(0).toUpperCase()}${value.slice(1)}`;
  return /[.!?”"]$/.test(capital) ? capital : `${capital}.`;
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
  // A conversation with no stored transcript is a 404: nothing to retry.
  const gone =
    query.isError &&
    Number(query.error?.statusCode ?? query.error?.response?.status) === 404;
  const data = query.isError ? null : query.data;
  const turns = data?.turns ?? [];
  const topic = data?.topic ?? null;
  // The conversation's text is no longer stored: what its reading recorded.
  const reading = data?.text_missing ? data.reading : null;
  const asked = sentence(reading?.asked);
  const did = sentence(reading?.did);
  const quotes = reading?.quotes ?? [];
  const observe = data?.links?.session_url || data?.links?.trace_url;
  const attrs = Object.entries(point.attrs ?? {});
  const ended = labels[point.outcome] ?? point.outcome;
  const outcome = point.outcome === "unclear" ? null : ended;
  const subtitle = outcome
    ? `${group.topic.name} · ${outcome}`
    : group.topic.name;
  let conversation;
  if (query.isLoading) conversation = <Skeleton height={120} />;
  else if (gone)
    conversation = (
      <Typography variant="s1" color="text.secondary">
        {query.error?.message || "No retained transcript"}
      </Typography>
    );
  else if (query.isError)
    conversation = (
      <ErrorState
        title="Conversation unavailable"
        onRetry={() => query.refetch()}
      />
    );
  else if (data?.content_unavailable)
    conversation = (
      <Stack gap={1}>
        <Typography variant="s1" color="text.secondary">
          {UNAVAILABLE_TEXT}
        </Typography>
        {quotes.length > 0 && (
          <Typography variant="s1" color="text.secondary">
            Quoted from it when it was read:
          </Typography>
        )}
        {quotes.map((quote) => (
          <Box
            key={quote}
            sx={{ p: 1.5, borderRadius: 1, bgcolor: "action.hover" }}
          >
            <Typography variant="s1">{`“${quote}”`}</Typography>
          </Box>
        ))}
      </Stack>
    );
  else if (data?.text_missing)
    conversation = (
      <Stack gap={1}>
        <Typography variant="s1" color="text.secondary">
          {`The ${one}'s own words are no longer stored. Quoted from it:`}
        </Typography>
        {quotes.length ? (
          quotes.map((quote) => (
            <Box
              key={quote}
              sx={{ p: 1.5, borderRadius: 1, bgcolor: "action.hover" }}
            >
              <Typography variant="s1">{`“${quote}”`}</Typography>
            </Box>
          ))
        ) : (
          <Typography variant="s1" color="text.secondary">
            Nothing was quoted.
          </Typography>
        )}
      </Stack>
    );
  else if (turns.length)
    conversation = (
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
              {turn.broke && " · First issue"}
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
    );
  else
    conversation = (
      <Typography variant="s1" color="text.secondary">
        No retained transcript
      </Typography>
    );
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
            {subtitle}
          </Typography>
        </Box>
        <IconButton size="small" aria-label="Close" onClick={onClose}>
          <Iconify icon="solar:close-linear" width={18} />
        </IconButton>
      </Stack>
      <Stack gap={2}>
        {point.label && (
          <Box
            sx={{
              p: 1.5,
              borderLeft: "2px solid",
              borderColor: "divider",
              bgcolor: "action.hover",
            }}
          >
            <Typography variant="s1">{point.label}</Typography>
          </Box>
        )}
        {asked && (
          <Section title="What they asked">
            <Typography variant="s1">{asked}</Typography>
          </Section>
        )}
        {did && (
          <Section title="What the AI did">
            <Typography variant="s1">{did}</Typography>
          </Section>
        )}
        {topic?.name && (
          <Section title="Topic">
            <Typography variant="s1">{topic.name}</Typography>
          </Section>
        )}
        <Stack direction="row" flexWrap="wrap" gap={0.75}>
          {outcome && (
            <Chip
              size="small"
              color={OUTCOME_TONE[point.outcome] ?? "default"}
              label={outcome}
            />
          )}
          {point.day && (
            <Chip
              size="small"
              variant="outlined"
              label={formatDay(point.date ?? point.day)}
            />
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
        <Section title="Conversation">{conversation}</Section>
      </Stack>
      {((topic?.id && onOpenTopic) || observe) && (
        <Stack
          direction="row"
          justifyContent="flex-end"
          gap={1}
          sx={{ mt: "auto", pt: 2 }}
        >
          {topic?.id && onOpenTopic && (
            <Button
              size="small"
              color="inherit"
              onClick={() => onOpenTopic(topic, point.id)}
            >
              Open {topic.name || "topic"}
            </Button>
          )}
          {observe && (
            <Button
              component={RouterLink}
              to={observe}
              size="small"
              variant="outlined"
              color="inherit"
            >
              Open in Observe
            </Button>
          )}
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
  // Opens the dot's topic page at this conversation; left out where the
  // page is the topic's own.
  onOpenTopic: PropTypes.func,
};
