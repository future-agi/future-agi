import React, { useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from "@mui/material";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import {
  filteredWhyTip,
  refOpens,
  seeWhyTip,
} from "src/sections/topics/why/whyEntry";
import OutcomeBar from "../OutcomeBars";
import TopicRowMenu, { ROW_MENU_CLASS } from "../TopicRowMenu";
import TopicTrend from "../TopicTrend";
import { Delta, TopicChip } from "../TopicAttention";
import {
  UNPROVEN_CHANGE,
  deltaText,
  metric,
  signedChange,
} from "../exploreModel";
import { chipTip, shownChips, strongChange, worsened } from "./liveModel";
import { silentChipTip } from "../topic/topicPageModel";

// Live Topics' Table view, as the design draws it: Topic (with its chips),
// Sessions (with a small outcome bar), Share, the measure, Change (coloured
// only when the move is big enough to show elsewhere), Users, Avg cost and
// a 14-day trend. Clicking a header sorts by it (again: the other way);
// clicking a row opens the topic.

const cell = (topic, key) => {
  switch (key) {
    case "name":
      return String(topic.name || "").toLowerCase();
    case "sessions":
      return topic.sessions;
    case "share":
      return topic.share;
    case "measure":
      return topic.measure?.value;
    case "change":
      return topic.measure?.delta;
    case "users":
      return topic.users;
    case "cost":
      return topic.cost?.per_session_usd ?? topic.facts?.cost?.per_session;
    default:
      return null;
  }
};

const missing = (value) =>
  value == null || (typeof value === "number" && !Number.isFinite(value));

/** The rows sorted by a column; empty values always last. */
function sortRows(topics, key, direction) {
  if (!key) return topics;
  const sign = direction === "asc" ? 1 : -1;
  return [...topics].sort((a, b) => {
    const x = cell(a, key);
    const y = cell(b, key);
    if (missing(x) || missing(y))
      return Number(missing(x)) - Number(missing(y));
    if (typeof x === "string") return sign * x.localeCompare(y);
    return sign * (x - y);
  });
}

const right = { textAlign: "right", whiteSpace: "nowrap" };
// The row's ⋯ shows on its hover or keyboard focus.
const SHOW_MENU = `&:hover .${ROW_MENU_CLASS}, &:focus-within .${ROW_MENU_CLASS}`;
const UNSORTED = { key: null, direction: "desc" };

/** A header sort in the Sort button's words: "Topic A–Z", "Users, highest
 * first". */
function tableSortLabel(label, key, direction) {
  if (key === "name") return `${label} ${direction === "asc" ? "A–Z" : "Z–A"}`;
  return `${label}, ${direction === "asc" ? "lowest" : "highest"} first`;
}

// A change too small to call out, or one the server can't tell from the usual
// ups and downs: grey, with a sign for the arrow the others have.
function QuietChange({ delta, unit, unproven }) {
  return (
    <Typography
      component="span"
      variant="s1"
      color="text.secondary"
      title={unproven ? UNPROVEN_CHANGE : undefined}
    >
      {signedChange(deltaText(delta, unit))}
    </Typography>
  );
}
QuietChange.propTypes = {
  delta: PropTypes.number.isRequired,
  unit: PropTypes.string,
  unproven: PropTypes.bool,
};

/**
 * The sessions in none of the listed topics (`otherRow`), after them: the
 * same numbers, with nothing to open and nothing called out.
 */
function OtherTableRow({ row, max, model, tip, feel }) {
  const { measure } = model;
  const delta = row.measure?.delta;
  const quiet = { ...right, color: "text.secondary" };
  return (
    <TableRow data-testid="other-table-row" sx={{ height: ROW_HEIGHT.default }}>
      <TableCell>
        <Tooltip title={tip} arrow describeChild placement="top-start">
          <Typography component="span" variant="s1" color="text.secondary">
            {row.name}
          </Typography>
        </Tooltip>
      </TableCell>
      <TableCell sx={quiet}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          gap={1}
        >
          <Box sx={{ width: 120, display: "flex" }}>
            {(row.outcomes || (feel && row.feelings)) && (
              <OutcomeBar
                topic={row}
                max={max}
                soft
                muted
                dense
                labels={model.outcome_labels}
                feel={feel}
              />
            )}
          </Box>
          <span>{formatCount(row.sessions)}</span>
        </Stack>
      </TableCell>
      <TableCell sx={quiet}>{formatPercent(row.share)}</TableCell>
      <TableCell sx={quiet}>
        {metric(row.measure?.value, measure.unit)}
      </TableCell>
      <TableCell sx={quiet}>
        {Number.isFinite(delta) && Math.abs(delta) > 1e-8 ? (
          <QuietChange delta={delta} unit={measure.unit} />
        ) : (
          "–"
        )}
      </TableCell>
      <TableCell sx={quiet}>
        {Number.isFinite(row.users) ? formatCount(row.users) : "–"}
      </TableCell>
      <TableCell sx={quiet}>{metric(cell(row, "cost"), "usd")}</TableCell>
      <TableCell />
      <TableCell sx={{ width: 40, p: 0 }} />
    </TableRow>
  );
}
OtherTableRow.propTypes = {
  row: PropTypes.object.isRequired,
  max: PropTypes.number.isRequired,
  model: PropTypes.object.isRequired,
  tip: PropTypes.string.isRequired,
  feel: PropTypes.bool,
};

/** The sessions that have nothing to sort ({sessions, share}), counted. */
function NothingToSortTableRow({ name, tip, counted, testId }) {
  const quiet = { ...right, color: "text.secondary" };
  return (
    <TableRow data-testid={testId} sx={{ height: ROW_HEIGHT.default }}>
      <TableCell>
        <Tooltip title={tip ?? ""} arrow describeChild placement="top-start">
          <Typography component="span" variant="s1" color="text.secondary">
            {name}
          </Typography>
        </Tooltip>
      </TableCell>
      <TableCell sx={quiet}>{formatCount(counted.sessions)}</TableCell>
      <TableCell sx={quiet}>{formatPercent(counted.share)}</TableCell>
      <TableCell colSpan={6} />
    </TableRow>
  );
}
NothingToSortTableRow.propTypes = {
  name: PropTypes.string.isRequired,
  tip: PropTypes.string,
  counted: PropTypes.object.isRequired,
  testId: PropTypes.string.isRequired,
};

export default function LiveTopicTable({
  model,
  topics,
  topicPath,
  onOpen,
  handoffs,
  askDenied,
  limit,
  other = null,
  otherNote = "",
  noProblem = null,
  noFeeling = null,
  sort: heldSort,
  onSort,
  feel = false,
}) {
  const navigate = useNavigate();
  // The page holds the header sort when it names it on its Sort button;
  // else the table keeps its own.
  const [ownSort, setOwnSort] = useState(UNSORTED);
  const sort = onSort ? heldSort ?? UNSORTED : ownSort;
  const { measure } = model;
  const units = model.unit_label?.many || "sessions";
  const max = Math.max(
    1,
    other?.sessions || 0,
    ...topics.map((t) => t.sessions || 0),
  );
  const rows = sortRows(topics, sort.key, sort.direction).slice(0, limit);
  const columns = [
    { key: "name", label: "Topic" },
    {
      key: "sessions",
      label: units.charAt(0).toUpperCase() + units.slice(1),
      align: "right",
    },
    { key: "share", label: "Share", align: "right" },
    { key: "measure", label: measure.label, align: "right" },
    { key: "change", label: "Change", align: "right" },
    { key: "users", label: "Users", align: "right" },
    { key: "cost", label: "Avg cost", align: "right" },
    { key: null, label: "Trend", align: "right" },
  ];
  // A change chip opens its explanation, as on the bars, where one is saved
  // or a change fits by timing. Under filters a saved one opens unfiltered,
  // and its tooltip says so.
  const whyOf = (topic) =>
    handoffs.whyOn && refOpens(topic.why)
      ? {
          onWhy: () => handoffs.explain(topic),
          whyTip: handoffs.filtered
            ? filteredWhyTip(topic.why, units)
            : seeWhyTip(topic.why),
        }
      : {};
  // A first click on the measure or its change puts the worst first: the
  // lowest rate and the biggest drop where higher is better, the highest
  // where lower is better.
  const worstFirst = measure.higher_is_better === false ? "desc" : "asc";
  const firstDirection = (key) =>
    key === "name"
      ? "asc"
      : key === "measure" || key === "change"
        ? worstFirst
        : "desc";
  const choose = (key) => {
    const flipped = sort.direction === "desc" ? "asc" : "desc";
    const direction = sort.key === key ? flipped : firstDirection(key);
    const label = columns.find((column) => column.key === key)?.label;
    const next = {
      key,
      direction,
      label: tableSortLabel(label, key, direction),
    };
    if (onSort) onSort(next);
    else setOwnSort(next);
  };
  return (
    <Box sx={{ overflowX: "auto" }}>
      <Table size="small" sx={{ minWidth: 900 }} aria-label="Topics">
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            {columns.map((column) => (
              <TableCell
                key={column.label}
                align={column.align}
                sortDirection={
                  column.key && sort.key === column.key ? sort.direction : false
                }
              >
                {column.key ? (
                  <TableSortLabel
                    active={sort.key === column.key}
                    direction={
                      sort.key === column.key ? sort.direction : "desc"
                    }
                    onClick={() => choose(column.key)}
                  >
                    {column.label}
                  </TableSortLabel>
                ) : (
                  column.label
                )}
              </TableCell>
            ))}
            <TableCell sx={{ width: 40 }} />
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((topic) => {
            const strong = strongChange(topic.measure, measure.unit);
            const chips = shownChips(topic.chips, strong ? ["got_worse"] : []);
            const delta = topic.measure?.delta;
            const open = () => navigate(topicPath(topic));
            return (
              <TableRow
                key={topic.id}
                hover
                onClick={(event) => {
                  // Links, buttons and the ⋯ menu (in its own layer) keep
                  // their own clicks.
                  const inside = event.currentTarget.contains(event.target);
                  if (!inside || event.target.closest?.("a,button")) return;
                  open();
                }}
                sx={{
                  height: ROW_HEIGHT.default,
                  cursor: "pointer",
                  [SHOW_MENU]: { opacity: 1 },
                }}
              >
                <TableCell sx={{ maxWidth: 320 }}>
                  <Stack direction="row" alignItems="center" gap={0.75}>
                    <Typography
                      component={RouterLink}
                      to={topicPath(topic)}
                      variant="s1"
                      noWrap
                      sx={{
                        fontWeight: 500,
                        color: "text.primary",
                        textDecoration: "none",
                        "&:hover": { textDecoration: "underline" },
                      }}
                    >
                      {topic.name}
                    </Typography>
                    {chips.map((id) => (
                      <TopicChip
                        key={id}
                        id={id}
                        dense
                        live
                        tip={
                          id === "silent_failure" || id === "no_errors"
                            ? silentChipTip(topic.silent, units)
                            : chipTip(id, units)
                        }
                      />
                    ))}
                  </Stack>
                </TableCell>
                <TableCell sx={right}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="flex-end"
                    gap={1}
                  >
                    {/* The design's 120px bar: its length the sessions, its
                        segments each outcome's share (each feeling's, on
                        How users feel). */}
                    <Box sx={{ width: 120, display: "flex" }}>
                      {(topic.outcomes || (feel && topic.feelings)) && (
                        <OutcomeBar
                          topic={topic}
                          max={max}
                          soft
                          dense
                          labels={model.outcome_labels}
                          feel={feel}
                        />
                      )}
                    </Box>
                    <span>{formatCount(topic.sessions)}</span>
                  </Stack>
                </TableCell>
                <TableCell sx={right}>{formatPercent(topic.share)}</TableCell>
                <TableCell sx={right}>
                  {metric(topic.measure?.value, measure.unit)}
                </TableCell>
                <TableCell sx={right}>
                  {strong ? (
                    <Delta
                      reading={topic.measure}
                      measure={measure}
                      comparison={topic.comparison}
                      compact
                      {...whyOf(topic)}
                    />
                  ) : Number.isFinite(delta) && Math.abs(delta) > 1e-8 ? (
                    <QuietChange
                      delta={delta}
                      unit={measure.unit}
                      unproven={topic.measure.significant === false}
                    />
                  ) : (topic.chips ?? []).includes("new") &&
                    topic.measure?.previous == null ? (
                    // Nothing before it to compare with.
                    <Typography
                      component="span"
                      variant="s1"
                      color="text.secondary"
                    >
                      New
                    </Typography>
                  ) : (
                    "–"
                  )}
                </TableCell>
                <TableCell sx={right}>
                  {Number.isFinite(topic.users)
                    ? formatCount(topic.users)
                    : "–"}
                </TableCell>
                <TableCell sx={right}>
                  {metric(cell(topic, "cost"), "usd")}
                </TableCell>
                <TableCell sx={right}>
                  <Box sx={{ display: "inline-flex" }}>
                    {/* Red on a clear drop, as its Change is; grey else. */}
                    <TopicTrend
                      sparkline={topic.sparkline ?? []}
                      measure={topic.measure_daily}
                      release={topic.release ?? undefined}
                      tone={
                        worsened(topic.measure, measure) ? "worse" : "quiet"
                      }
                    />
                  </Box>
                </TableCell>
                <TableCell sx={{ width: 40, p: 0 }}>
                  {!model.subset && (
                    <TopicRowMenu
                      live
                      whyOn={handoffs.whyOn}
                      topic={topic}
                      busy={handoffs.busy}
                      askDenied={askDenied}
                      onOpen={onOpen}
                      onExplain={handoffs.explain}
                      onCheck={handoffs.check}
                      onReport={handoffs.report}
                      unitsWord={units}
                      sessionsLink={handoffs.sessions}
                      listName={handoffs.listName}
                      onEdit={handoffs.edit}
                      onHide={handoffs.hide}
                    />
                  )}
                </TableCell>
              </TableRow>
            );
          })}
          {/* The sessions in none of the topics, then those with no problem
              (where it falls short) or no feeling shown (how users feel), so
              the rows add up to every session, as the bars' last rows do. */}
          {other && (
            <OtherTableRow
              row={other}
              max={max}
              model={model}
              tip={otherNote}
              feel={feel}
            />
          )}
          {noProblem?.sessions > 0 && (
            <NothingToSortTableRow
              testId="no-problem-table-row"
              name="No problem found"
              counted={noProblem}
            />
          )}
          {noFeeling && (
            <NothingToSortTableRow
              testId="no-feeling-table-row"
              name={noFeeling.name}
              tip={noFeeling.tip}
              counted={noFeeling}
            />
          )}
        </TableBody>
      </Table>
    </Box>
  );
}
LiveTopicTable.propTypes = {
  model: PropTypes.object.isRequired,
  topics: PropTypes.array.isRequired,
  topicPath: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  handoffs: PropTypes.object.isRequired,
  askDenied: PropTypes.bool,
  limit: PropTypes.number.isRequired,
  // The sessions in none of the topics (otherRow), and what they are.
  other: PropTypes.object,
  otherNote: PropTypes.string,
  // Where it falls short: {sessions, share} that went fine.
  noProblem: PropTypes.object,
  // How users feel: those whose user showed no feeling (noFeelingRow).
  noFeeling: PropTypes.object,
  // The header sort {key, direction, label} when the page holds it, and
  // where a header click sends the next one.
  sort: PropTypes.object,
  onSort: PropTypes.func,
  // How users feel: the small bars are filled by feeling.
  feel: PropTypes.bool,
};
