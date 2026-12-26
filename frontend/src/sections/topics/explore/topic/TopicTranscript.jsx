import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import SideDrawer from "src/components/side-drawer";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useTranscript } from "../api/topicSessionsApi";
import { shortDay } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";
import { brokeReason, shortId } from "./topicPageModel";

// One conversation, read in full, in a right drawer titled "<Session>
// <id>": its outcome and topic, its attributes, a strip with one mark per
// turn (red where it broke), then the chat with a red "Broke here" tag.
// Under the chat, "Ended badly · N this week": how many more of the topic
// ended badly per day, with the way to the fix plan and to all of them.
// The footer moves it out of the topic and opens the topic's sessions in
// Sessions (Trace for a project read by traces or calls).

// One conversation's outcome: its label and badge colour, renamed by the
// server's outcome_labels in the project's words.
const OUTCOMES = {
  resolved: ["Resolved", "success"],
  partial: ["Partly resolved", "warning"],
  escalated: ["Escalated", "warning"],
  unresolved: ["Unresolved", "error"],
  unclear: ["Unclear", "default"],
};
const ROLES = { user: "User", agent: "Agent", tool: "Tool" };
// A conversation whose text is stored but can't be read in full
// (`content_unavailable`): it says so, never shows a part of it, and keeps
// its reading's summary.
const UNAVAILABLE_TEXT = "This conversation's text can't be shown.";
const DAYS_SHOWN = 14;
const WEEK = 7;
const DAY_MS = 86400000;
// A message longer than this opens folded, so the next one is in reach.
const LONG_CHARS = 1200;
const LONG_LINES = 20;
const FOLDED_LINES = 14;
// With more marks than this, the timeline draws them with no gap.
const TOUCHING = 60;

const cap = (text) => text.charAt(0).toUpperCase() + text.slice(1);

// One mark per message: red where it broke, darker for the user, faint for
// a tool, the accent for the agent.
const markColor = (status, role) =>
  status === "broke"
    ? "error.main"
    : status === "error"
      ? "warning.main"
      : role === "user"
        ? "text.disabled"
        : role === "tool"
          ? "action.selected"
          : "primary.light";

function Timeline({ timeline }) {
  const broke = timeline.findIndex((item) => item.status === "broke");
  const tip = `${timeline.length} ${timeline.length === 1 ? "turn" : "turns"}${broke >= 0 ? ` · broke at turn ${broke + 1}` : ""}`;
  return (
    <Tooltip title={tip} arrow describeChild>
      <Stack
        direction="row"
        // A long conversation's marks touch, so they all fit the drawer.
        gap={timeline.length > TOUCHING ? 0 : 0.5}
        data-testid="transcript-timeline"
        aria-label={tip}
        role="img"
      >
        {timeline.map((item, i) => (
          <Box
            key={i}
            data-status={item.status}
            sx={{
              flex: "1 1 0",
              height: 6,
              borderRadius: "2px",
              bgcolor: markColor(item.status, item.role),
            }}
          />
        ))}
      </Stack>
    </Tooltip>
  );
}
Timeline.propTypes = { timeline: PropTypes.array.isRequired };

// What the drawer does not show of a long conversation, with the way to all
// of it in Observe.
function NotShown({ children, observe }) {
  return (
    <Typography variant="s1" color="text.secondary">
      {children}
      {observe && (
        <>
          {" "}
          <Link component={RouterLink} to={observe} color="inherit">
            Open in Observe
          </Link>
        </>
      )}
    </Typography>
  );
}
NotShown.propTypes = { children: PropTypes.node, observe: PropTypes.string };

// How many turns' tool calls the drawer does not list, or not all of them.
const turnsUnlisted = (turns) =>
  new Set(turns.filter((turn) => turn.steps_unlisted).map((turn) => turn.turn))
    .size;

// A message as it was written, a long one folded with Show more.
function TurnText({ text }) {
  const [open, setOpen] = useState(false);
  const long = text.length > LONG_CHARS || text.split("\n").length > LONG_LINES;
  return (
    <>
      <Typography
        component="div"
        variant="m3"
        sx={{
          whiteSpace: "pre-wrap",
          overflowWrap: "anywhere",
          ...(long &&
            !open && {
              display: "-webkit-box",
              WebkitLineClamp: FOLDED_LINES,
              WebkitBoxOrient: "vertical",
              overflow: "hidden",
            }),
        }}
      >
        {text}
      </Typography>
      {long && (
        <Button
          size="small"
          color="inherit"
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          sx={{ mt: 0.5, ml: -1 }}
        >
          {open ? "Show less" : "Show more"}
        </Button>
      )}
    </>
  );
}
TurnText.propTypes = { text: PropTypes.string.isRequired };

/**
 * "Ended badly · N this week": the topic's sessions that ended badly in the
 * page's time range (`start` to `end`), as the page counts them (`count`),
 * with a bar for each of the last 14 days (the range's darker, a release
 * dashed), Fix plan → (the suggested fix in its tooltip) and Open all →. A
 * range of 7 days that starts partway through a day touches 8 dates, so the
 * bars alone do not add up to its count.
 */
export function EndedBadly({
  days,
  count = null,
  start = null,
  end = null,
  release,
  fix,
  onFixPlan,
  openAll,
  units,
}) {
  const shown = (days ?? []).slice(-DAYS_SHOWN);
  if (!shown.length) return null;
  const counts = shown.map((day) => Number(day.count) || 0);
  const max = Math.max(1, ...counts);
  const first = Date.parse(start);
  const since = Number.isFinite(first)
    ? new Date(first).toISOString().slice(0, 10)
    : shown[Math.max(0, shown.length - WEEK)].date;
  const inRange = shown.map((day) => day.date >= since);
  const total = Number.isFinite(count)
    ? count
    : counts.reduce((sum, n, i) => sum + (inRange[i] ? n : 0), 0);
  const span = Math.round((Date.parse(end) - first) / DAY_MS);
  const when =
    Number.isFinite(span) && span !== WEEK ? "in this time range" : "this week";
  const at = release ? shown.findIndex((day) => day.date === release.date) : -1;
  const tip = `Similar ${units} in this topic that ended badly, per day for the last ${shown.length} days. Darker bars = ${when.replace(/^in /, "")}${at >= 0 ? `; dashed line = ${release.label}` : ""}.`;
  return (
    <Stack
      gap={1}
      sx={{ ...panel, p: 1.5 }}
      component="section"
      aria-label="Ended badly"
    >
      <Stack direction="row" alignItems="center" gap={1}>
        <Tooltip title={tip} arrow describeChild>
          <Typography component="h3" sx={titleStyle}>
            Ended badly
          </Typography>
        </Tooltip>
        <Box sx={{ flex: 1 }} />
        <Typography variant="s1" color="text.secondary">
          <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
            {formatCount(total)}
          </Box>{" "}
          {when}
        </Typography>
      </Stack>
      <Box
        aria-hidden="true"
        sx={{
          position: "relative",
          height: 44,
          display: "flex",
          alignItems: "flex-end",
          gap: "2px",
        }}
      >
        {shown.map((day, i) => (
          <Box
            key={day.date}
            title={`${shortDay(day.date)} · ${formatCount(day.count)}`}
            sx={{
              flex: "1 1 0",
              height: `${Math.max(2, ((Number(day.count) || 0) / max) * 100)}%`,
              borderRadius: "2px 2px 0 0",
              bgcolor: inRange[i] ? "error.main" : "status.neutral.border",
              opacity: inRange[i] ? 0.85 : 0.6,
            }}
          />
        ))}
        {at >= 0 && (
          <Box
            data-testid="ended-badly-release"
            sx={{
              position: "absolute",
              insetBlock: 0,
              left: `${((at + 0.5) / shown.length) * 100}%`,
              borderLeft: "1px dashed",
              borderColor: "text.secondary",
            }}
          />
        )}
      </Box>
      <Stack direction="row" justifyContent="flex-end" gap={1}>
        {fix && onFixPlan && (
          <Tooltip
            arrow
            describeChild
            title={`Suggested fix: ${fix} Opens the 4-step plan on the topic page.`}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              startIcon={<Iconify icon="solar:routing-2-linear" width={13} />}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
              onClick={onFixPlan}
            >
              Fix plan
            </Button>
          </Tooltip>
        )}
        {openAll && (
          <Tooltip title={openAll.tip} arrow describeChild>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              component={RouterLink}
              to={openAll.to}
              endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
            >
              Open all
            </Button>
          </Tooltip>
        )}
      </Stack>
    </Stack>
  );
}
EndedBadly.propTypes = {
  // [{date, count}], oldest first.
  days: PropTypes.array,
  // How many ended badly in the time range, as the page counts them.
  count: PropTypes.number,
  // The page's time range, ISO.
  start: PropTypes.string,
  end: PropTypes.string,
  // {date, label}: a release on one of the days.
  release: PropTypes.object,
  fix: PropTypes.string,
  onFixPlan: PropTypes.func,
  // {to, tip}: every one of them in Sessions.
  openAll: PropTypes.object,
  units: PropTypes.string,
};

/**
 * The transcript drawer. `listName` is the list the topic's sessions open
 * in ("Sessions" or "Trace") and `openAll` that list's address for the
 * topic; `endedBadly` the props of the card under the chat, or null.
 */
export default function TopicTranscript({
  projectId,
  lens,
  id,
  close,
  topicId,
  topicName,
  unitOne = "session",
  labels,
  canEdit = false,
  onRemove,
  listName = "Sessions",
  openAll,
  endedBadly,
}) {
  const query = useTranscript(projectId, id, lens);
  const [removing, setRemoving] = useState(false);
  // A conversation with no stored transcript is a 404: there is nothing to
  // retry, so it reads as the empty state, with the server's message.
  const gone =
    query.isError &&
    Number(query.error?.statusCode ?? query.error?.response?.status) === 404;
  const loaded = Boolean(query.data) && !query.isError && !query.isLoading;
  const data = loaded ? query.data : null;
  const inTopic = data?.topic?.id === topicId;
  const removable = loaded && canEdit && Boolean(onRemove) && inTopic;
  const observe = data?.links?.session_url || data?.links?.trace_url || null;
  const turns = data?.turns ?? [];
  const unlisted = turnsUnlisted(turns);
  const broke = turns.findIndex((turn) => turn.broke);
  const outcome = OUTCOMES[data?.outcome];
  const chips = (data?.chips ?? []).filter((chip) => chip?.value);
  const title = `${cap(unitOne)} ${shortId(id)}`;
  const shortName = lens === "short" ? topicName : null;
  const remove = async () => {
    if (removing) return;
    setRemoving(true);
    const done = await onRemove({ unit_id: id });
    setRemoving(false);
    if (done) close();
  };
  return (
    <SideDrawer
      open
      onClose={close}
      size="md"
      PaperProps={{ "aria-label": title, sx: { p: 2.5 } }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 2 }}>
        <Stack gap={0.75} sx={{ minWidth: 0, flex: 1 }}>
          <Typography
            component="h2"
            variant="m2"
            title={String(id)}
            sx={{ overflowWrap: "anywhere" }}
          >
            {title}
          </Typography>
          {loaded && (
            <Stack direction="row" alignItems="center" gap={1}>
              {outcome && (
                <Chip
                  size="small"
                  label={labels?.[data.outcome] || outcome[0]}
                  color={outcome[1]}
                />
              )}
              <Typography variant="s1" color="text.secondary" noWrap>
                {data.topic?.name || topicName || "Unsorted"}
              </Typography>
            </Stack>
          )}
        </Stack>
        {observe && (
          <Tooltip title={`Open this ${unitOne} in Observe`} arrow>
            <IconButton
              size="small"
              component={RouterLink}
              to={observe}
              aria-label={`Open this ${unitOne} in Observe`}
            >
              <Iconify icon="solar:square-top-down-linear" width={14} />
            </IconButton>
          </Tooltip>
        )}
        <Button color="inherit" size="small" onClick={close}>
          Close
        </Button>
      </Stack>
      {gone ? (
        <Stack gap={0.5}>
          <Typography variant="s1" fontWeight={600}>
            No retained transcript
          </Typography>
          {query.error?.message && (
            <Typography variant="s1" color="text.secondary">
              {query.error.message}
            </Typography>
          )}
        </Stack>
      ) : query.isError ? (
        <ErrorState title="Conversation unavailable" onRetry={query.refetch} />
      ) : query.isLoading ? (
        <Skeleton height={160} />
      ) : (
        <Stack gap={2}>
          {chips.length > 0 && (
            <Box>
              <Tooltip
                arrow
                describeChild
                title={chips
                  .map((chip) => `${chip.label || chip.key}: ${chip.value}`)
                  .join(" · ")}
              >
                <Chip
                  size="small"
                  variant="outlined"
                  label={`${chips[0].value}${chips.length > 1 ? ` +${chips.length - 1}` : ""}`}
                  sx={{ maxWidth: 240 }}
                />
              </Tooltip>
            </Box>
          )}
          {Array.isArray(data?.timeline) && data.timeline.length > 0 && (
            <Timeline timeline={data.timeline} />
          )}
          {turns.length ? (
            <Stack gap={1.5}>
              {unlisted > 0 && (
                <NotShown observe={observe}>
                  {`Any tool calls in ${formatCount(unlisted)} ${unlisted === 1 ? "turn" : "turns"} of this conversation are not all listed here.`}
                </NotShown>
              )}
              {turns.map((turn) => (
                <React.Fragment key={turn.index}>
                  {turn.omitted_before > 0 && (
                    <NotShown observe={observe}>
                      {`${formatCount(turn.omitted_before)} ${turn.omitted_before === 1 ? "turn" : "turns"} not shown.`}
                    </NotShown>
                  )}
                  <Box
                    sx={{
                      p: 1.5,
                      borderRadius: 1,
                      bgcolor: turn.broke ? "status.danger.bg" : "action.hover",
                      ...(turn.broke && {
                        borderLeft: "2px solid",
                        borderColor: "error.main",
                      }),
                    }}
                  >
                    <Stack direction="row" alignItems="center" gap={1}>
                      <Typography variant="s1" fontWeight={600}>
                        {turn.tool?.name || ROLES[turn.role] || turn.role}
                      </Typography>
                      {turn.broke && (
                        <Tooltip
                          arrow
                          describeChild
                          title={cap(brokeReason(turn, turns, shortName))}
                        >
                          <Chip
                            size="small"
                            color="error"
                            variant="outlined"
                            icon={
                              <Iconify
                                icon="solar:danger-circle-linear"
                                width={13}
                              />
                            }
                            label="Broke here"
                          />
                        </Tooltip>
                      )}
                    </Stack>
                    <TurnText text={turn.text ?? ""} />
                  </Box>
                </React.Fragment>
              ))}
            </Stack>
          ) : data?.content_unavailable ? (
            <Stack gap={0.5}>
              <Typography variant="s1" fontWeight={600}>
                {UNAVAILABLE_TEXT}
              </Typography>
              {data.summary && (
                <Typography variant="s1" color="text.secondary">
                  {data.summary}
                </Typography>
              )}
            </Stack>
          ) : (
            <Typography variant="s1">
              {data?.summary || "No retained transcript"}
            </Typography>
          )}
          {inTopic && broke >= 0 && endedBadly && (
            <EndedBadly {...endedBadly} />
          )}
        </Stack>
      )}
      {(removable || openAll) && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          gap={1}
          sx={{ mt: "auto", pt: 2 }}
        >
          {removable && (
            <Tooltip
              arrow
              describeChild
              title={`Moves this ${unitOne} out of ${topicName}. You can undo it from the message that follows.`}
            >
              <Button
                color="inherit"
                size="small"
                disabled={removing}
                onClick={remove}
              >
                Remove from topic
              </Button>
            </Tooltip>
          )}
          {openAll && (
            <Tooltip title={openAll.tip} arrow describeChild>
              <Button
                component={RouterLink}
                to={openAll.to}
                variant="outlined"
                color="inherit"
                size="small"
              >
                Open in {listName}
              </Button>
            </Tooltip>
          )}
        </Stack>
      )}
    </SideDrawer>
  );
}
TopicTranscript.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  id: PropTypes.string.isRequired,
  close: PropTypes.func.isRequired,
  // The topic whose page this is: Remove from topic shows only for a
  // conversation in it.
  topicId: PropTypes.string,
  topicName: PropTypes.string,
  unitOne: PropTypes.string,
  labels: PropTypes.object,
  canEdit: PropTypes.bool,
  // Moves the conversation out; resolves truthy once moved.
  onRemove: PropTypes.func,
  listName: PropTypes.string,
  // {to, tip}: the topic's sessions in Sessions (or Trace).
  openAll: PropTypes.object,
  endedBadly: PropTypes.object,
};
