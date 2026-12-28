import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  ListSubheader,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useReviewDecision, useTopicReview } from "../api/reviewApi";
import { errorMessage } from "../api/configApi";
import { formatDay, groupName } from "./mapLayers";
import { keepTyping } from "./mapPanelModel";

// A suggested group on the map (a possible new topic that fits no topic
// yet): how it grew day by day, what its users said, the topic it sits
// next to, and the Review queue's three decisions on it.

const SECTION = { fontWeight: 600 };
const WRAP = { overflowWrap: "anywhere" };
const CHIP = { color: "status.discovery.fg", mr: 0.75 };
// A long topic name ends in an ellipsis before its count.
const NAME_CELL = {
  flex: 1,
  minWidth: 0,
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};

/** What the bars say, day by day from the first day with any: what a
 * screen reader reads, and what the focused chart shows. */
function dailySummary(daily, days) {
  const first = daily.findIndex((n) => n > 0);
  if (first < 0) return "Per day: none yet";
  const said = daily
    .slice(first)
    .map((n, i) => `${formatDay(days[first + i])} ${formatCount(n)}`);
  return `Per day: ${said.join(", ")}`;
}

/** The suggestion's units a day, the bars in the discovery colour from its
 * first day. Each bar names its day and count; the chart can be focused,
 * and then reads every day. */
function DailyBars({ daily, days }) {
  const peak = Math.max(1, ...daily);
  const first = daily.findIndex((n) => n > 0);
  const summary = dailySummary(daily, days);
  return (
    <Tooltip
      title={summary}
      describeChild
      arrow
      placement="top"
      disableHoverListener
    >
      <Box
        role="img"
        tabIndex={0}
        aria-label={summary}
        sx={{
          display: "flex",
          alignItems: "flex-end",
          gap: "2px",
          height: 28,
          borderRadius: 0.5,
          "&:focus-visible": {
            outline: (t) => `2px solid ${t.palette.border.focus}`,
          },
        }}
      >
        {daily.map((n, i) => (
          <Tooltip
            key={days[i] ?? i}
            title={`${formatDay(days[i])}: ${formatCount(n)}`}
            placement="top"
          >
            <Box
              sx={{
                flex: 1,
                minHeight: "1px",
                height: `${(100 * n) / peak}%`,
                borderRadius: "1px",
                bgcolor:
                  first >= 0 && i >= first
                    ? "status.discovery.solid"
                    : "divider",
              }}
            />
          </Tooltip>
        ))}
      </Box>
    </Tooltip>
  );
}

DailyBars.propTypes = {
  daily: PropTypes.array.isRequired,
  days: PropTypes.array.isRequired,
};

/** Merge into ▾: the topic it sits next to first, then every topic with
 * its size, searchable. */
function MergeMenu({ anchor, suggested, topics, unit, onPick, onClose }) {
  const [query, setQuery] = useState("");
  const wanted = query.trim().toLowerCase();
  // The suggested topic heads the menu once; a search lists every match.
  const shown = topics.filter(
    (t) =>
      t.name.toLowerCase().includes(wanted) &&
      (wanted || t.id !== suggested?.id),
  );
  const row = (topic) => (
    <MenuItem key={topic.id} title={topic.name} onClick={() => onPick(topic)}>
      <Box sx={NAME_CELL}>{topic.name}</Box>
      {Number.isFinite(topic.size) && (
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ pl: 2, flexShrink: 0 }}
        >
          {formatCount(topic.size)} {unit}
        </Typography>
      )}
    </MenuItem>
  );
  return (
    <Menu
      anchorEl={anchor}
      open={Boolean(anchor)}
      onClose={onClose}
      MenuListProps={{ "aria-label": "Merge into" }}
      slotProps={{ paper: { sx: { width: 300 } } }}
    >
      <Box sx={{ px: 1, pb: 0.5 }} onKeyDown={keepTyping}>
        <FormSearchField
          fullWidth
          searchQuery={query}
          onChange={(event) => setQuery(event.target.value)}
          placeholder="Find a topic…"
          inputProps={{ "aria-label": "Find a topic" }}
        />
      </Box>
      {suggested && !query && (
        <ListSubheader
          sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
        >
          Suggested
        </ListSubheader>
      )}
      {suggested && !query && row(suggested)}
      {!query && (
        <ListSubheader
          sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
        >
          All topics
        </ListSubheader>
      )}
      {shown.map(row)}
    </Menu>
  );
}

MergeMenu.propTypes = {
  anchor: PropTypes.object,
  suggested: PropTypes.object,
  topics: PropTypes.array.isRequired,
  unit: PropTypes.string.isRequired,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

/**
 * The panel of a suggested group: its size and first day, the per-day
 * bars, three examples (its users' own words first), the topic it sits
 * next to, and Add as topic, Merge into ▾ and Ignore (with Undo).
 */
export default function SuggestionPanel({
  topic,
  points,
  projectId,
  topics,
  days,
  meta,
  canWrite,
  onClose,
  onOpenTopic,
  onMerged,
  onDecided,
  onAdded,
}) {
  const decision = useReviewDecision();
  const review = useTopicReview(projectId, "want");
  const [merge, setMerge] = useState(null);
  const [more, setMore] = useState(null);
  const { emerging } = topic;
  const unit = meta.unit_label?.many ?? "sessions";
  const grouping = meta.lens_label ?? "What users want";
  const item = review.data?.items?.find((i) => i.id === emerging?.review_id);
  // Its users' words stay while a decision on it is pending, though the
  // queue drops the item at once: the last ones read are kept.
  const kept = useRef([]);
  if (item?.quotes?.length) kept.current = item.quotes;
  const quotes = kept.current;
  const examples = useMemo(() => {
    const said = quotes.map((q) => q.quote).filter(Boolean);
    const seen = new Set(said.map((s) => s.toLowerCase()));
    const out = [...said];
    // Then the summaries of its own dots, never a neighbouring group's.
    for (const p of points ?? []) {
      const text = p.label?.trim();
      if (p.topicId && p.topicId !== topic.topic_id) continue;
      if (!text || seen.has(text.toLowerCase())) continue;
      seen.add(text.toLowerCase());
      out.push(text);
      if (out.length >= 3) break;
    }
    return out.slice(0, 3);
  }, [quotes, points, topic.topic_id]);
  const next = emerging?.merge_into;
  let suggested = null;
  if (next) suggested = topics.find((t) => t.id === next.topic_id);
  if (next && !suggested) suggested = { id: next.topic_id, name: next.name };
  const decide = async (action, into = null) => {
    try {
      const done = await decision.mutateAsync({
        projectId,
        itemId: emerging.review_id,
        action,
        into: into?.id ?? null,
        name: action === "accept" ? topic.name : null,
        listLens: "want",
      });
      return done ?? {};
    } catch (err) {
      enqueueSnackbar(errorMessage(err, "Could not update this suggestion."), {
        variant: "error",
      });
      return null;
    }
  };
  const add = async () => {
    const done = await decide("accept");
    if (!done) return;
    // map.js:1966-1971: the island turns into the new topic, sorting in.
    onAdded?.(topic.id, done.topic_id ?? null);
    // Suggestions are new topics of What users want.
    const added = { id: done.topic_id, name: topic.name, lens: "want" };
    enqueueSnackbar(`Added “${topic.name}” to ${grouping} · sorting 30 days`, {
      variant: "success",
      action: done.topic_id ? (
        <Button color="inherit" size="small" onClick={() => onOpenTopic(added)}>
          Open topic
        </Button>
      ) : undefined,
    });
    onClose();
  };
  const mergeInto = async (target) => {
    setMerge(null);
    const done = await decide("merge", target);
    if (!done) return;
    onMerged?.(points, target);
    // map.js:1983-1987: no longer an island, at once; the map refits.
    onDecided?.(topic.id, true);
    const into = { id: target.id, name: target.name, lens: "want" };
    enqueueSnackbar(
      `Merged “${topic.name}” into “${target.name}”. Its ${formatCount(topic.size)} ${unit} move there after the next sort run, in about 10 minutes.`,
      {
        variant: "success",
        action: (
          <Button
            color="inherit"
            size="small"
            onClick={() => onOpenTopic(into)}
          >
            Open topic
          </Button>
        ),
      },
    );
    onClose();
  };
  const ignore = async () => {
    const done = await decide("ignore");
    if (!done) return;
    onDecided?.(topic.id, true);
    const stays = `Its ${unit} stay under Other`;
    const again = "it will not be suggested again unless it doubles";
    enqueueSnackbar(`Ignored “${topic.name}”. ${stays}, and ${again}.`, {
      variant: "success",
      action: (key) => (
        <Button
          color="inherit"
          size="small"
          onClick={async () => {
            closeSnackbar(key);
            const back = await decide("reopen");
            if (!back) return;
            onDecided?.(topic.id, false);
            enqueueSnackbar("Suggestion back in Review", { variant: "info" });
          }}
        >
          Undo
        </Button>
      ),
    });
    onClose();
  };
  return (
    <Stack
      component="aside"
      aria-label="Suggested group"
      // Enter on the map leads here.
      tabIndex={-1}
      spacing={1.5}
      sx={{
        width: { xs: "100%", md: 300 },
        flexShrink: 0,
        p: 1.5,
        m: { md: 1 },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        overflowY: "auto",
        maxHeight: { md: "clamp(410px, 48vh, 540px)" },
      }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography variant="m1" component="h3" sx={WRAP}>
            {groupName(topic)}
          </Typography>
          {/* Not named by the model yet: the words it is known by. */}
          {topic.words && (
            <Typography variant="s1" color="text.secondary" sx={WRAP}>
              Common words: {topic.words}
            </Typography>
          )}
          <Typography variant="s3" color="text.secondary">
            <Box component="span" sx={CHIP}>
              Suggested
            </Box>
            {formatCount(topic.size ?? emerging?.sessions ?? 0)} {unit}
            {topic.since ? ` · since ${topic.since}` : ""}
          </Typography>
        </Box>
        <IconButton
          size="small"
          aria-label="Close suggestion"
          onClick={onClose}
        >
          <Iconify icon="solar:close-linear" width={14} />
        </IconButton>
      </Stack>
      {emerging?.daily?.length > 0 && (
        <Stack spacing={0.5}>
          <Typography variant="s1" sx={SECTION}>
            Per day
          </Typography>
          <DailyBars daily={emerging.daily} days={days} />
        </Stack>
      )}
      {examples.length > 0 && (
        <Stack spacing={0.75}>
          <Typography variant="s1" sx={SECTION}>
            Examples
          </Typography>
          {examples.map((text) => (
            <Typography key={text} variant="s1" sx={WRAP}>
              {text}
            </Typography>
          ))}
        </Stack>
      )}
      {next && (
        <Typography variant="s1" color="text.secondary">
          Sits next to {next.name}
        </Typography>
      )}
      {/* The design's three decisions; anything else (Review new topics,
          opened on this card) waits under ⋯, as the panel footers do. */}
      {(canWrite || emerging?.review_id) && (
        <Stack
          direction="row"
          flexWrap="wrap"
          alignItems="center"
          gap={1}
          sx={{ pt: 0.5 }}
        >
          {canWrite && (
            <>
              <Button
                size="small"
                variant="outlined"
                disabled={decision.isPending}
                onClick={add}
              >
                Add as topic
              </Button>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                disabled={decision.isPending}
                endIcon={
                  <Iconify icon="solar:alt-arrow-down-linear" width={13} />
                }
                onClick={(event) => setMerge(event.currentTarget)}
              >
                Merge into
              </Button>
              <Button
                size="small"
                color="inherit"
                disabled={decision.isPending}
                onClick={ignore}
              >
                Ignore
              </Button>
            </>
          )}
          {emerging?.review_id && (
            <>
              <Box sx={{ flex: 1 }} />
              <Tooltip title="More actions" arrow>
                <IconButton
                  size="small"
                  aria-label="More actions"
                  aria-haspopup="menu"
                  onClick={(event) => setMore(event.currentTarget)}
                >
                  <Iconify icon="solar:menu-dots-bold" width={14} />
                </IconButton>
              </Tooltip>
              <Menu
                anchorEl={more}
                open={Boolean(more)}
                onClose={() => setMore(null)}
                anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
                transformOrigin={{ vertical: "top", horizontal: "right" }}
              >
                <MenuItem
                  onClick={() => {
                    setMore(null);
                    onOpenTopic(topic);
                  }}
                >
                  Open in Review
                </MenuItem>
              </Menu>
            </>
          )}
        </Stack>
      )}
      <MergeMenu
        anchor={merge}
        suggested={suggested}
        topics={topics}
        unit={unit}
        onPick={mergeInto}
        onClose={() => setMerge(null)}
      />
    </Stack>
  );
}

SuggestionPanel.propTypes = {
  topic: PropTypes.object.isRequired,
  points: PropTypes.array.isRequired,
  projectId: PropTypes.string,
  topics: PropTypes.array.isRequired,
  days: PropTypes.array.isRequired,
  meta: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  onOpenTopic: PropTypes.func.isRequired,
  onMerged: PropTypes.func,
  // (island id, decided): merged or ignored here (true), or undone (false).
  onDecided: PropTypes.func,
  // (island id, new topic id): added as a topic here.
  onAdded: PropTypes.func,
};
