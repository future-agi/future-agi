import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  IconButton,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import SideDrawer from "src/components/side-drawer";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { Link as RouterLink } from "react-router-dom";
import { useTopicSessions } from "../api/topicSessionsApi";
import { compactCount } from "../live/liveModel";
import { brokeReason } from "./topicPageModel";
import { shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";

// The topic's conversations: three examples the server picks to cover how
// its sessions end, each a card with the ask and the reply that broke (or
// the last reply). The whole card opens the transcript; an × on hover moves
// the session out of the topic. "All N" opens every conversation, paged, in
// a drawer. The examples don't refresh on their own, so cards don't swap
// while someone reads them.

// One conversation's outcome: its label and badge colour. The server's
// outcome_labels rename them in the project's words.
const OUTCOMES = {
  resolved: ["Resolved", "success"],
  partial: ["Partly resolved", "warning"],
  escalated: ["Escalated", "warning"],
  unresolved: ["Unresolved", "error"],
  unclear: ["Unclear", "default"],
};
// The outcomes a conversation broke on: only these tint the reply where it
// broke.
const BROKE = new Set(["unresolved", "escalated"]);
const PAGE_SIZE = 20;
const REMOVE_CLASS = "topic-card-remove";

const row = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const subtitle = { typography: "s1", color: "text.secondary" };
const chipRow = {
  display: "flex",
  alignItems: "center",
  gap: 0.75,
  minWidth: 0,
};
// Three cards a row on a wide screen, one on a phone.
const grid = {
  display: "grid",
  gridTemplateColumns: { xs: "1fr", md: "repeat(3,minmax(0,1fr))" },
  gap: 1.5,
};

/** The prefix a screen reader hears before a line of the conversation. */
const spoken = (who, broke) =>
  who === "user"
    ? "Asked: "
    : broke
      ? "Reply where it broke: "
      : "Last reply: ";

/**
 * One line of a conversation: what the user asked, or the agent's reply,
 * tinted where the conversation broke. `label` is what a screen reader
 * hears first.
 */
export function Turn({ who, text, broke = false, label, reason }) {
  return (
    <Box
      component="span"
      title={broke ? `Broke here${reason ? `: ${reason}` : ""}` : undefined}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 0.75,
        minWidth: 0,
        px: 0.75,
        py: 0.25,
        borderRadius: "4px",
        ...(broke && { bgcolor: "status.danger.bg" }),
      }}
    >
      <Iconify
        icon={who === "user" ? "solar:user-linear" : "solar:cpu-bolt-linear"}
        width={13}
        aria-hidden="true"
        sx={{ mt: 0.25, flexShrink: 0, color: "text.secondary" }}
      />
      <Typography
        component="span"
        variant="s1"
        title={text}
        sx={{
          minWidth: 0,
          overflow: "hidden",
          overflowWrap: "anywhere",
          display: "-webkit-box",
          WebkitLineClamp: 2,
          WebkitBoxOrient: "vertical",
        }}
      >
        <Box component="span" sx={visuallyHidden}>
          {label ?? spoken(who, broke)}
        </Box>
        {text}
      </Typography>
    </Box>
  );
}
Turn.propTypes = {
  who: PropTypes.oneOf(["user", "agent"]).isRequired,
  text: PropTypes.string.isRequired,
  broke: PropTypes.bool,
  label: PropTypes.string,
  // Why it broke there, after "Broke here: ".
  reason: PropTypes.string,
};

// The outcome chip and one attribute chip; the attribute's tooltip names
// every attribute the conversation carries.
function Chips({ item, labels }) {
  const outcome = OUTCOMES[item.outcome];
  const attributes = (item.chips ?? []).filter((chip) => chip?.value);
  const first = attributes[0];
  return (
    <>
      {outcome && (
        <Chip
          component="span"
          size="small"
          label={labels?.[item.outcome] || outcome[0]}
          color={outcome[1]}
        />
      )}
      {first && (
        <Chip
          component="span"
          size="small"
          variant="outlined"
          label={first.value}
          title={attributes
            .map((chip) => `${chip.label || chip.key}: ${chip.value}`)
            .join(" · ")}
          sx={{ maxWidth: 180 }}
        />
      )}
    </>
  );
}
Chips.propTypes = {
  item: PropTypes.object.isRequired,
  labels: PropTypes.object,
};

// A conversation moved out of the topic: it stays as a card that says so,
// with Undo, while the counts refresh.
function MovedCard({ onUndo }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      data-testid="topic-card-moved"
      sx={{
        p: 1.5,
        minHeight: 120,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
      }}
    >
      <Iconify
        icon="solar:check-circle-linear"
        width={16}
        aria-hidden="true"
        sx={{ color: "success.main", flexShrink: 0 }}
      />
      <Typography variant="s1" sx={{ flex: 1 }}>
        Moved out
      </Typography>
      <Button size="small" variant="text" onClick={onUndo}>
        Undo
      </Button>
    </Stack>
  );
}
MovedCard.propTypes = { onUndo: PropTypes.func.isRequired };

function ConversationCard({ item, labels, open, canEdit, onRemove, brokeTip }) {
  const reply = item.broke_reply || "";
  const broke = BROKE.has(item.outcome) && item.broke_turn != null;
  // A tool reply that said the step did not happen gives the transcript's
  // reason ("the tool reply says otherwise").
  const tools = item.tool_failed
    ? [{ role: "tool", tool: { status: "error" } }]
    : [];
  const reason = broke ? brokeReason({ role: "agent" }, tools, brokeTip) : null;
  return (
    <Box
      sx={{
        position: "relative",
        minWidth: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        [`&:hover .${REMOVE_CLASS}, &:focus-within .${REMOVE_CLASS}`]: {
          opacity: 1,
        },
      }}
    >
      <ButtonBase
        onClick={() => open(item.unit_id)}
        sx={{
          width: "100%",
          height: "100%",
          p: 1.5,
          gap: 1,
          display: "flex",
          flexDirection: "column",
          alignItems: "stretch",
          justifyContent: "flex-start",
          textAlign: "left",
          borderRadius: 1,
          "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
        }}
      >
        <Box component="span" sx={{ ...chipRow, pr: canEdit ? 3 : 0 }}>
          <Chips item={item} labels={labels} />
        </Box>
        <Turn who="user" text={item.ask || item.summary || item.unit_id} />
        {reply && (
          <Turn who="agent" text={reply} broke={broke} reason={reason} />
        )}
      </ButtonBase>
      {canEdit && (
        <Tooltip title="Remove from topic" arrow>
          <IconButton
            size="small"
            className={REMOVE_CLASS}
            aria-label="Remove from topic"
            onClick={() => onRemove(item)}
            sx={{
              position: "absolute",
              top: 6,
              right: 6,
              opacity: 0,
              "&:focus-visible": { opacity: 1 },
              "@media (hover: none)": { opacity: 1 },
            }}
          >
            <Iconify icon="solar:close-linear" width={13} />
          </IconButton>
        </Tooltip>
      )}
    </Box>
  );
}
ConversationCard.propTypes = {
  item: PropTypes.object.isRequired,
  labels: PropTypes.object,
  open: PropTypes.func.isRequired,
  canEdit: PropTypes.bool,
  onRemove: PropTypes.func,
  // A falls-short topic's name: why its conversations broke.
  brokeTip: PropTypes.string,
};

/**
 * Every conversation of the topic, paged, in a right drawer: All or Ended
 * badly, with Previous and Next. It reads only while open; a row opens its
 * transcript, which stacks over the drawer.
 */
export function AllConversations({
  projectId,
  topicId,
  range,
  isOpen,
  onClose,
  open,
  total,
  units,
  unitOne,
  labels,
}) {
  const [cursors, setCursors] = useState([]);
  const [failed, setFailed] = useState(false);
  const query = useTopicSessions(projectId, topicId, {
    ...range,
    kind: failed ? "ended_badly" : "all",
    cursor: cursors.at(-1),
    page_size: PAGE_SIZE,
    enabled: isOpen,
  });
  const result = query.data;
  const count = Number.isFinite(result?.total) ? result.total : total;
  return (
    <SideDrawer
      open={isOpen}
      onClose={onClose}
      size="md"
      PaperProps={{ "aria-label": "All conversations", sx: { p: 2.5 } }}
    >
      <Stack {...row} sx={{ mb: 2 }}>
        <Typography component="h2" variant="m2">
          Conversations
        </Typography>
        {Number.isFinite(count) && (
          <Box sx={subtitle}>
            {formatCount(count)} {count === 1 ? unitOne : units}
          </Box>
        )}
        <Box sx={{ flex: 1 }} />
        <Button color="inherit" size="small" onClick={onClose}>
          Close
        </Button>
      </Stack>
      <Stack spacing={1}>
        {/* A filter, so both choices show and the selected one reads as on. */}
        <ToggleButtonGroup
          exclusive
          size="small"
          value={failed ? "ended_badly" : "all"}
          aria-label="Which conversations"
          onChange={(_, next) => {
            if (!next) return;
            setFailed(next === "ended_badly");
            setCursors([]);
          }}
          sx={{ alignSelf: "flex-start" }}
        >
          <ToggleButton value="all">All</ToggleButton>
          <ToggleButton value="ended_badly">Ended badly</ToggleButton>
        </ToggleButtonGroup>
        {query.isError ? (
          <ErrorState
            title="Could not load conversations"
            onRetry={query.refetch}
          />
        ) : query.isLoading ? (
          <Skeleton height={120} />
        ) : (
          <>
            {result?.rows?.map((item) => (
              <ButtonBase
                key={item.unit_id}
                onClick={() => open(item.unit_id)}
                sx={{
                  py: 1,
                  gap: 0.5,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "stretch",
                  textAlign: "left",
                  borderTop: "1px solid",
                  borderColor: "divider",
                  "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
                }}
              >
                <Box component="span" sx={{ ...chipRow, px: 0.75 }}>
                  <Chips item={item} labels={labels} />
                  <Box
                    component="span"
                    sx={{ ...subtitle, ml: "auto", whiteSpace: "nowrap" }}
                  >
                    {shortDay(item.started_at)}
                  </Box>
                </Box>
                <Turn
                  who="user"
                  text={item.ask || item.summary || item.unit_id}
                />
                {item.broke_reply && BROKE.has(item.outcome) && (
                  <Turn who="agent" text={item.broke_reply} broke />
                )}
              </ButtonBase>
            ))}
            {!result?.rows?.length && (
              <Typography variant="s1" color="text.secondary">
                No matching conversations
              </Typography>
            )}
            <Stack {...row} justifyContent="flex-end">
              <Button
                size="small"
                disabled={!cursors.length}
                onClick={() => setCursors(cursors.slice(0, -1))}
              >
                Previous
              </Button>
              <Button
                size="small"
                disabled={!result?.next_cursor}
                onClick={() => setCursors([...cursors, result.next_cursor])}
              >
                Next
              </Button>
            </Stack>
          </>
        )}
      </Stack>
    </SideDrawer>
  );
}
AllConversations.propTypes = {
  projectId: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  range: PropTypes.object.isRequired,
  isOpen: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  open: PropTypes.func.isRequired,
  total: PropTypes.number,
  units: PropTypes.string,
  unitOne: PropTypes.string,
  labels: PropTypes.object,
};

export default function TopicConversations({
  projectId,
  topicId,
  range,
  units = "sessions",
  unitOne = "session",
  labels,
  open,
  moved = {},
  onRemove,
  onUndo,
  canEdit = false,
  openAll = null,
  brokeTip = null,
}) {
  const [all, setAll] = useState(false);
  const query = useTopicSessions(projectId, topicId, {
    ...range,
    kind: "examples",
    refetch: false,
  });
  const rows = query.data?.rows ?? [];
  const total = query.data?.total;
  return (
    <Stack
      spacing={1.5}
      sx={{ ...panel, p: 2 }}
      component="section"
      aria-label="Conversations"
    >
      <Stack {...row}>
        <Tooltip
          arrow
          describeChild
          title={`3 examples picked to cover how ${units} in this topic end. Open one to read it in full.`}
        >
          <Typography component="h3" sx={titleStyle}>
            Conversations
          </Typography>
        </Tooltip>
        <Box sx={{ flex: 1 }} />
        {/* "All N →" opens every one in Sessions (or Trace), filtered to
            the topic; without that list, in the paged drawer. */}
        {Number.isFinite(total) && total > rows.length && (
          <Tooltip
            arrow
            describeChild
            title={openAll?.tip || `Open all ${formatCount(total)} ${units}`}
          >
            <Button
              variant="text"
              size="small"
              endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}
              {...(openAll
                ? { component: RouterLink, to: openAll.to }
                : { onClick: () => setAll(true) })}
            >
              All {compactCount(total)}
            </Button>
          </Tooltip>
        )}
      </Stack>
      {query.isError ? (
        <ErrorState
          title="Could not load conversations"
          onRetry={query.refetch}
        />
      ) : query.isLoading ? (
        <Box sx={grid} aria-busy="true">
          {[0, 1, 2].map((i) => (
            <Skeleton key={i} variant="rounded" height={120} />
          ))}
        </Box>
      ) : rows.length ? (
        <Box sx={grid}>
          {rows.map((item) =>
            moved[item.unit_id] ? (
              <MovedCard
                key={item.unit_id}
                onUndo={() => onUndo?.(item.unit_id)}
              />
            ) : (
              <ConversationCard
                key={item.unit_id}
                item={item}
                labels={labels}
                open={open}
                canEdit={canEdit && Boolean(onRemove)}
                onRemove={onRemove}
                brokeTip={brokeTip}
              />
            ),
          )}
        </Box>
      ) : (
        <Typography variant="s1" color="text.secondary">
          No conversations in this time range
        </Typography>
      )}
      <AllConversations
        projectId={projectId}
        topicId={topicId}
        range={range}
        isOpen={all}
        onClose={() => setAll(false)}
        open={open}
        total={total}
        units={units}
        unitOne={unitOne}
        labels={labels}
      />
    </Stack>
  );
}
TopicConversations.propTypes = {
  projectId: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  range: PropTypes.object.isRequired,
  // The project's unit words ("sessions" / "session", "runs" / "run").
  units: PropTypes.string,
  unitOne: PropTypes.string,
  // The outcomes in the project's words, by bucket.
  labels: PropTypes.object,
  // Opens a conversation's transcript by its unit id.
  open: PropTypes.func.isRequired,
  // The conversations moved out of the topic here, by unit id.
  moved: PropTypes.object,
  onRemove: PropTypes.func,
  onUndo: PropTypes.func,
  canEdit: PropTypes.bool,
  // {to, tip}: every conversation of the topic in Sessions (or Trace).
  openAll: PropTypes.object,
  // A falls-short topic's name: why its conversations broke.
  brokeTip: PropTypes.string,
};
