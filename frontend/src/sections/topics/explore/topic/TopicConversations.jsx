import React, { useRef, useState } from "react";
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
import { markSx } from "src/sections/projects/TracesDrawer/reader/readerStyles";
import {
  plain,
  tidy,
} from "src/sections/projects/TracesDrawer/reader/readerText";
import {
  OUTCOMES,
  isRead,
  nameOf,
  outcomeWords,
  quoteOf,
  usualOutcome,
  wantedOf,
} from "src/sections/projects/TracesDrawer/reading/readingWords";
import { rowWords } from "src/sections/projects/TracesDrawer/reading/verdictWords";
import { rowSx } from "../../conversation/listStyles";
import { useRestAhead, useSightAhead } from "../../conversation/readAhead";
import { ConversationRow } from "../../conversation/ReaderList";
import { useOpened } from "../../conversation/useConversationWalk";
import { useTopicSessions } from "../api/topicSessionsApi";
import { compactCount } from "../live/liveModel";
import { shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import { ALL_CONVERSATIONS, conversationMark } from "./conversationMark";

// The topic's conversations: three examples the server picks to cover how
// its sessions end, each a card that says what broke in the words of the
// conversation reader: its name, what the user wanted, and the quoted words
// with the reader's mark. The whole card opens the reader; an × on hover
// moves the session out of the topic. "All N" opens every conversation,
// paged, in a drawer. The examples don't refresh on their own, so cards
// don't swap while someone reads them.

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

// The rows of the reader's own list, here in a drawer of their own.
const plainRows = {
  mx: "-8px",
  "& .press": {
    font: "inherit",
    color: "inherit",
    background: "none",
    border: 0,
    cursor: "pointer",
  },
  "& .row:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
  },
  "& .sr": visuallyHidden,
};
const twoLines = {
  display: "-webkit-box",
  WebkitLineClamp: 2,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
  overflowWrap: "anywhere",
  typography: "s1",
  lineHeight: "17px",
};

// A conversation moved out of the topic: it stays as a card that says so,
// with Undo, while the counts refresh.
function MovedCard({ onUndo }) {
  const [busy, setBusy] = useState(false);
  const undo = async () => {
    setBusy(true);
    await onUndo();
    setBusy(false);
  };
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
        Removed
      </Typography>
      <Button size="small" variant="text" disabled={busy} onClick={undo}>
        {busy ? "Undoing…" : "Undo"}
      </Button>
    </Stack>
  );
}
MovedCard.propTypes = { onUndo: PropTypes.func.isRequired };

// What a card says of a conversation: what broke, what the user wanted, and
// the words that show it, red only when they are from the reply that broke.
// One that was not read says the user's words and the agent's last ones.
function CardWords({ item, one }) {
  const { diagnosis } = item;
  const read = isRead(diagnosis);
  const quote = quoteOf(diagnosis);
  const name = nameOf(diagnosis, {
    ask: item.ask || item.summary,
    id: item.unit_id,
    one,
  });
  const wanted = read ? wantedOf(diagnosis) : "";
  const reply = read ? "" : plain(item.broke_reply);
  return (
    <>
      <Box
        component="span"
        dir="auto"
        sx={{ typography: "reading_side", fontWeight: 600 }}
      >
        {name}
      </Box>
      {wanted && wanted !== name && (
        <Box
          component="span"
          dir="auto"
          sx={{ ...twoLines, color: "text.secondary" }}
        >
          <Box component="span" sx={visuallyHidden}>
            {"Wanted: "}
          </Box>
          {wanted}
        </Box>
      )}
      {quote && (
        <Box component="span" dir="auto" sx={{ ...twoLines, ...markSx }}>
          <Box component="span" sx={visuallyHidden}>
            {quote.broke ? "Where it broke: " : "Quoted: "}
          </Box>
          <span className={`q${quote.broke ? " red" : ""}`}>
            {tidy(quote.text)}
          </span>
        </Box>
      )}
      {reply && (
        <Box
          component="span"
          dir="auto"
          sx={{ ...twoLines, color: "text.secondary" }}
        >
          <Box component="span" sx={visuallyHidden}>
            {"Last reply: "}
          </Box>
          {reply}
        </Box>
      )}
    </>
  );
}
CardWords.propTypes = {
  item: PropTypes.object.isRequired,
  one: PropTypes.string,
};

function ConversationCard({
  item,
  one,
  labels,
  open,
  ahead,
  canEdit,
  onRemove,
}) {
  const outcome = OUTCOMES[item.outcome];
  return (
    <Box
      sx={{
        position: "relative",
        minWidth: 0,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        // Not while the card itself has the focus, as it has once its
        // conversation is closed: the button shows on its own focus.
        [`&:hover .${REMOVE_CLASS}`]: { opacity: 1 },
      }}
    >
      <ButtonBase
        {...conversationMark(item.unit_id)}
        {...ahead(item.unit_id)}
        onClick={() => open(item.unit_id, item)}
        sx={{
          // A button has letters of its own.
          font: "inherit",
          width: "100%",
          height: "100%",
          p: 1.5,
          gap: 0.75,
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
          {outcome && (
            <Chip
              component="span"
              size="small"
              label={outcomeWords(item.outcome, labels)}
              color={outcome[1]}
            />
          )}
          <Box
            component="span"
            sx={{ typography: "s1", color: "text.tertiary", ml: "auto" }}
          >
            {[
              rowWords(item.diagnosis?.verdict, item.diagnosis?.broke_turn),
              shortDay(item.started_at),
            ]
              .filter(Boolean)
              .join(", ")}
          </Box>
        </Box>
        <CardWords item={item} one={one} />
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
            {/* Not an ×, which reads as closing the card. */}
            <Iconify icon="solar:minus-circle-linear" width={14} />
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
  // What asks for it once the mouse rests on it (useRestAhead).
  ahead: PropTypes.func.isRequired,
  canEdit: PropTypes.bool,
  onRemove: PropTypes.func,
  one: PropTypes.string,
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
  ahead = () => ({}),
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
    // Each row says which words are from the reply that broke: the server
    // reads twenty conversations for it, so not again with every refresh.
    words: true,
    refetch: false,
    enabled: isOpen,
  });
  const [opened] = useOpened(topicId);
  const result = query.data;
  const usual = usualOutcome(result?.rows ?? []);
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
            <Box sx={{ ...plainRows, ...markSx, ...rowSx }}>
              {result?.rows?.map((item) => (
                <ConversationRow
                  key={item.unit_id}
                  {...conversationMark(item.unit_id)}
                  {...ahead(item.unit_id)}
                  row={item}
                  id={item.unit_id}
                  one={unitOne}
                  labels={labels}
                  usual={usual}
                  opened={opened.has(item.unit_id)}
                  day={shortDay(item.started_at)}
                  onClick={() =>
                    open(item.unit_id, item, { endedBadly: failed })
                  }
                />
              ))}
            </Box>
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
  ahead: PropTypes.func,
  total: PropTypes.number,
  units: PropTypes.string,
  unitOne: PropTypes.string,
  labels: PropTypes.object,
};

export default function TopicConversations({
  projectId,
  lens,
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
  opened = null,
}) {
  const [all, setAll] = useState(false);
  const query = useTopicSessions(projectId, topicId, {
    ...range,
    kind: "examples",
    refetch: false,
  });
  const rows = query.data?.rows ?? [];
  const total = query.data?.total;
  // The words of a conversation take a moment: those of the cards in sight are
  // read once the page is quiet, and of any one the mouse rests on.
  const conversations = { projectId, lens, one: unitOne };
  const cards = useRef(null);
  const read = useSightAhead(conversations, {
    box: cards,
    ids: rows.map((item) => item.unit_id).filter((id) => !moved[id]),
    opened,
  });
  const ahead = useRestAhead(conversations, read);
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
              {...ALL_CONVERSATIONS}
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
        <Box sx={grid} ref={cards}>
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
                ahead={ahead}
                canEdit={canEdit && Boolean(onRemove)}
                onRemove={onRemove}
                one={unitOne}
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
        ahead={ahead}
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
  // The grouping the topic is of: a conversation is read ahead in it.
  lens: PropTypes.string,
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
  // The one that is open over the page, by its unit id: no other is read ahead
  // of here meanwhile.
  opened: PropTypes.string,
};
