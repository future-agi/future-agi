import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import {
  filteredWhyTip,
  refOpens,
  seeWhyTip,
} from "src/sections/topics/why/whyEntry";
import OutcomeBar, { OutcomeLegend } from "./OutcomeBars";
import LiveTopicTable from "./live/LiveTopicTable";
import LiveTimeGrid from "./live/LiveTimeGrid";
import LiveCrossView from "./live/LiveCrossView";
import TopicRowMenu, { ROW_MENU_CLASS } from "./TopicRowMenu";
import TopicTrend from "./TopicTrend";
import TopicTimeline from "./TopicTimeline";
import { metric, shortDay } from "./exploreModel";
import { silentChipTip } from "./topic/topicPageModel";
import { isUnsorted } from "./topic/topicChips";
import { Delta, TopicChip, panel, titleStyle } from "./TopicAttention";
import {
  compactCount,
  shownChange,
  shownChips,
  splitOrder,
  splitTone,
  worsened,
} from "./live/liveModel";

const row = { direction: "row", alignItems: "center", gap: 1 };
const small = { typography: "s1", fontSize: 10, color: "text.secondary" };
const right = { textAlign: "right", whiteSpace: "nowrap" };
const pageSize = 50;
const capital = (word) => word.charAt(0).toUpperCase() + word.slice(1);
// A split group's fill, by how it compares with the same topic overall.
const TONE_FILL = { better: "success", worse: "danger" };
// A group no better or worse than All, in its cell and in the key alike.
const sameFill = (theme) => theme.palette.divider;
// The table's outcome columns, named in the project's words when the
// server sends them ("Completed", "Returned", "Failed" on runs).
const OUTCOME_COLUMNS = [
  ["resolved", "Resolved"],
  ["escalated", "Escalated"],
  ["unresolved", "Unresolved"],
];
const outcomeColumns = (words) =>
  OUTCOME_COLUMNS.map(([key, word]) => words?.[key] || word);

// A row's name tooltip, as the design's: its description and its share of
// all sessions ("Where a refund is · 7% of all sessions").
function nameTip(topic, units = "sessions") {
  const share = Number.isFinite(topic?.share)
    ? `${formatPercent(topic.share)} of all ${units}`
    : null;
  return [topic?.description || topic?.name, share].filter(Boolean).join(" · ");
}

// The New chip's tooltip: "First seen Nov 26", when the server says when.
const firstSeen = (topic) =>
  Number.isFinite(Date.parse(topic?.first_seen_at))
    ? `First seen ${shortDay(topic.first_seen_at)}`
    : undefined;
// A row chip's own words: the New chip's first day, the Few errors chip's
// signal ("Few or no errors in Error Feed, but 38% of users asked again").
const rowChipTip = (id, topic, units) => {
  if (id === "new") return firstSeen(topic);
  if (id === "silent_failure" || id === "no_errors")
    return silentChipTip(topic.silent, units);
  return undefined;
};

// A topic still sorting its last 30 days (added from Reports, review or a
// split): it has no counts to draw yet.
const isSortingRow = (topic) =>
  Boolean(topic?.sorting) || (topic?.chips ?? []).includes("sorting");

// Stripes for a bar with nothing to draw yet, and for "No problem".
const stripes = (theme) =>
  `repeating-linear-gradient(135deg, ${theme.palette.action.selected} 0 4px, ${theme.palette.action.hover} 4px 8px)`;

// The heading's count, as the design words it: "14 topics · 1 sorting". A
// topic still sorting, or one that couldn't sort, is not one of the topics
// counted yet.
function topicsCount(topics, live) {
  const sorting = live ? topics.filter(isSortingRow).length : 0;
  const unsorted = live
    ? topics.filter((t) => !isSortingRow(t) && isUnsorted(t)).length
    : 0;
  const counted = topics.length - sorting - unsorted;
  return [
    `${formatCount(counted)} ${counted === 1 ? "topic" : "topics"}`,
    sorting ? `${formatCount(sorting)} sorting` : null,
    unsorted ? `${formatCount(unsorted)} couldn't sort` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

// A sorting topic's placeholder bar.
function SortingBar() {
  return (
    <Tooltip
      arrow
      describeChild
      title="Sorting the last 30 days into this topic. Counts appear when it finishes."
    >
      <Box
        data-testid="sorting-bar"
        sx={{
          height: 12,
          width: "100%",
          borderRadius: "3px",
          backgroundImage: stripes,
        }}
      />
    </Tooltip>
  );
}

/**
 * Under the bars: the sessions in none of the topics (`otherRow`), on the
 * same scale, so the rows add up to every session ("Other · 63%"). It opens
 * nothing and is drawn calm: it is no topic.
 */
function OtherRow({ other, max, model, grid, slot, tip, feel }) {
  const { measure } = model;
  return (
    <Box
      data-testid="other-row"
      sx={{
        ...grid,
        py: 1,
        pr: "48px",
        minHeight: 40,
        typography: "s1",
        color: "text.secondary",
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Tooltip title={tip} arrow describeChild placement="top-start">
        <span>{`${other.name} · ${formatPercent(other.share)}`}</span>
      </Tooltip>
      <Tooltip
        title={`${formatCount(other.sessions)} ${model.unit_label?.many || "sessions"}`}
        arrow
        describeChild
      >
        <Box sx={right}>{compactCount(other.sessions)}</Box>
      </Tooltip>
      <Box className="topic-bar">
        <OutcomeBar
          topic={other}
          max={max}
          soft
          muted
          labels={model.outcome_labels}
          feel={feel}
        />
      </Box>
      <Box sx={{ ...right, pr: `${slot + 6}px` }}>
        {metric(other.measure?.value, measure.unit)}
      </Box>
    </Box>
  );
}
OtherRow.propTypes = {
  other: PropTypes.object.isRequired,
  max: PropTypes.number.isRequired,
  model: PropTypes.object.isRequired,
  grid: PropTypes.object.isRequired,
  slot: PropTypes.number.isRequired,
  tip: PropTypes.string.isRequired,
  feel: PropTypes.bool,
};

/**
 * Under the bars: the sessions that have nothing to sort, a hatched grey bar
 * on the same scale. Where AI falls short, those with no problem ("No
 * problem · 72%"); on How users feel, those whose user showed no feeling.
 */
function NothingToSortRow({ name, tip, counted, max, grid, testId }) {
  return (
    <Tooltip title={tip} arrow describeChild placement="top-start">
      <Box
        data-testid={testId}
        sx={{
          ...grid,
          py: 1,
          pr: "48px",
          typography: "s1",
          color: "text.secondary",
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        <span>
          {name} · {formatPercent(counted.share)}
        </span>
        <Box sx={right}>{compactCount(counted.sessions)}</Box>
        <Box className="topic-bar">
          <Box
            sx={{
              height: 12,
              borderRadius: "3px",
              width: `${Math.min(100, (100 * counted.sessions) / (max || 1))}%`,
              backgroundImage: stripes,
            }}
          />
        </Box>
        <span />
      </Box>
    </Tooltip>
  );
}
NothingToSortRow.propTypes = {
  name: PropTypes.string.isRequired,
  tip: PropTypes.string.isRequired,
  // {sessions, share} of them.
  counted: PropTypes.object.isRequired,
  max: PropTypes.number,
  grid: PropTypes.object.isRequired,
  testId: PropTypes.string.isRequired,
};

/**
 * A topic's cells: one a day, or one per split group. `compared` (a live
 * split) leads with All, the topic over every group, and colours each group
 * better, same or worse than All; `order` is the groups' reading order.
 */
function Cells({
  topic,
  days,
  measurement,
  mode,
  max,
  split,
  order,
  compared = false,
}) {
  const theme = useTheme();
  const trend = new Map(topic.sparkline.map((p) => [p.date, p.value]));
  const readings = new Map(topic.daily.map((p) => [p.date, p.value]));
  const all = topic.measure?.value;
  const items = split.length
    ? [
        ...(compared ? [{ n: topic.sessions, value: all, all: true }] : []),
        ...order.map((i) => topic.cells[i]),
      ]
    : days.map((date) => ({
        n: trend.get(date) ?? 0,
        value: measurement ? readings.get(date) : trend.get(date),
      }));
  const labels = [...(compared ? ["All"] : []), ...order.map((i) => split[i])];
  // What the project counts: "sessions", or its own unit ("runs").
  const many = topic.units?.many || "sessions";
  return items.map((cell, i) => {
    const unit = split.length || measurement ? mode.unit : "count";
    const value = cell?.value;
    const known = Number.isFinite(value);
    const level = known ? Math.min(1, Math.max(0, value / (max || 1))) : 0;
    const label = split.length ? labels[i] : shortDay(days[i]);
    const body = metric(value, unit);
    const verdict = compared && !cell?.all ? splitTone(value, all, mode) : null;
    const versus =
      verdict && verdict.tone !== "same"
        ? ` · ${verdict.tone} than All (${metric(all, unit)})`
        : "";
    const tip = cell?.tooFew
      ? `${label} · Too few observations`
      : `${label} · ${body}${cell?.n != null && unit !== "count" ? ` · ${cell.n} ${many}` : ""}${versus}`;
    const tone = TONE_FILL[verdict?.tone];
    let fill = alpha(seriesColor(theme, 0), 0.04 + 0.35 * level);
    if (!known) fill = "action.hover";
    else if (cell?.all) fill = "background.neutral";
    else if (tone)
      fill = alpha(
        theme.palette.status[tone].solid,
        0.08 + 0.37 * verdict.level,
      );
    else if (verdict) fill = sameFill(theme);
    return (
      <Box
        key={i}
        title={tip}
        aria-label={tip}
        data-tone={verdict?.tone}
        sx={{
          py: 0.5,
          textAlign: "center",
          borderRadius: "3px",
          fontSize: 10,
          fontWeight: cell?.all ? 600 : undefined,
          bgcolor: fill,
          color: known ? "text.primary" : "text.disabled",
        }}
      >
        {body}
      </Box>
    );
  });
}
Cells.propTypes = {
  topic: PropTypes.object.isRequired,
  days: PropTypes.array.isRequired,
  measurement: PropTypes.bool,
  mode: PropTypes.object.isRequired,
  max: PropTypes.number,
  split: PropTypes.array.isRequired,
  order: PropTypes.array.isRequired,
  compared: PropTypes.bool,
};

// The key to a live split's colours.
function SplitLegend() {
  const theme = useTheme();
  const { status } = theme.palette;
  return (
    <Stack {...row} sx={{ ...small, whiteSpace: "nowrap" }}>
      {[
        ["Better", alpha(status.success.solid, 0.45)],
        ["Same", sameFill(theme)],
        ["Worse", alpha(status.danger.solid, 0.45)],
      ].map(([name, color]) => (
        <Stack key={name} direction="row" alignItems="center" gap={0.75}>
          <Box
            sx={{ height: 8, width: 8, borderRadius: "2px", bgcolor: color }}
          />
          <span>{name}</span>
        </Stack>
      ))}
    </Stack>
  );
}

function TopicGrid({
  model,
  topics,
  view,
  topicPath,
  onOpen,
  handoffs,
  askDenied,
  limit,
  highlight = null,
  other = null,
  otherNote = "",
  noProblem = null,
  noFeeling = null,
  tableSort,
  onTableSort,
  feel = false,
}) {
  const { measure, splits } = model;
  const split = splits.length > 0;
  const matrix = split || view === "matrix" || view === "time";
  const table = view === "table";
  const bars = !matrix && !table;
  // Live Topics reads calmer: no trend column, short counts, a change chip
  // only for a big change, and full colour only on the rows that got worse.
  // A saved report's table stays as it was.
  const live = model.source === "live";
  const trend = bars && !live;
  // A live split leads with All and reads its versions oldest to newest.
  const compared = live && split;
  const order = compared ? splitOrder(splits) : splits.map((_, i) => i);
  // The topic whose ⋯ menu is open.
  const [menuFor, setMenuFor] = useState(null);
  // A fixed slot for the change chip, so every value ends at the same x.
  const slot = measure.unit === "pct" ? 44 : 64;
  const days = useMemo(
    () =>
      [...new Set(topics.flatMap((t) => t.sparkline.map((p) => p.date)))]
        .sort()
        .slice(-14),
    [topics],
  );
  const measured =
    view === "matrix" &&
    topics.some((t) => t.daily.some((p) => Number.isFinite(p.value)));
  const max = Math.max(
    1,
    other?.sessions ?? 0,
    ...topics.map((t) => t.sessions),
  );
  const cellMax =
    (split || measured) && measure.unit === "pct"
      ? 1
      : topics.reduce(
          (high, t) =>
            Math.max(
              high,
              ...(split ? t.cells : measured ? t.daily : t.sparkline).map(
                (d) => d?.value ?? 0,
              ),
            ),
          0,
        );
  const labels = split
    ? [...(compared ? ["All"] : []), ...order.map((i) => splits[i])]
    : days.map(shortDay);
  // On live Topics the table's last column fits the measure's name on one
  // line beside the change chip's slot.
  const measureWidth = live ? 150 : 115;
  const grid = {
    display: "grid",
    alignItems: "center",
    columnGap: matrix ? 0.75 : 1.5,
    px: 2,
    minWidth: 0,
    gridTemplateColumns: matrix
      ? `minmax(155px,1.7fr) repeat(${Math.max(1, labels.length)},minmax(58px,1fr))`
      : table
        ? model.basic
          ? `minmax(180px,2fr) 78px 68px 85px 105px ${measureWidth}px`
          : `minmax(180px,2fr) 78px 68px 85px 85px 100px 88px ${measureWidth}px`
        : trend
          ? "minmax(150px,1.35fr) 68px minmax(135px,2.5fr) minmax(105px,.8fr) 60px"
          : "minmax(150px,1.35fr) 68px minmax(135px,2.5fr) minmax(120px,.8fr)",
    ...(bars && {
      "@media (max-width: 800px)": {
        gridTemplateColumns: "minmax(0,1fr) 54px minmax(74px,auto)",
        px: 1.25,
        columnGap: 1,
        "& .topic-trend": { display: "none" },
        "& .topic-bar": { gridColumn: "1 / -1", gridRow: 2, mt: 0.5 },
      },
    }),
  };
  const empty = matrix && !labels.length;
  // Live Topics' table is the design's sortable table.
  if (table && live)
    return (
      <LiveTopicTable
        model={model}
        topics={topics}
        topicPath={topicPath}
        onOpen={onOpen}
        handoffs={handoffs}
        askDenied={askDenied}
        limit={limit}
        other={other}
        otherNote={otherNote}
        noProblem={noProblem}
        noFeeling={noFeeling}
        sort={tableSort}
        onSort={onTableSort}
        feel={feel}
      />
    );
  return (
    <Box sx={{ overflowX: "auto" }}>
      <Box
        sx={{
          minWidth: matrix
            ? 210 + labels.length * 68
            : table
              ? 825 + measureWidth
              : 0,
        }}
      >
        <Box
          sx={{
            ...grid,
            ...small,
            py: 0.875,
            bgcolor: "background.neutral",
            pr: "48px",
            borderBottom: "1px solid",
            borderColor: "divider",
            ...(bars && { "& .topic-bar": { m: 0 } }),
          }}
        >
          <span>Topic</span>
          {matrix ? (
            labels.map((label, i) => (
              <Typography
                title={label}
                variant="s1"
                noWrap
                key={i}
                sx={{ textAlign: "center", fontSize: 10 }}
              >
                {label}
              </Typography>
            ))
          ) : (
            <>
              <Box sx={right}>
                {capital(model.unit_label?.many || "Sessions")}
              </Box>
              {table ? (
                <>
                  {[
                    "Share",
                    ...(model.basic
                      ? ["Users"]
                      : outcomeColumns(model.outcome_labels)),
                    `Cost / ${model.unit_label?.one || "session"}`,
                  ].map((label) => (
                    <Box key={label} sx={right}>
                      {label}
                    </Box>
                  ))}
                </>
              ) : (
                <span className="topic-bar" />
              )}
              <Box
                title={table && live ? measure.label : undefined}
                sx={{
                  textAlign: "right",
                  overflowWrap: "anywhere",
                  ...(live && { pr: `${slot + 6}px` }),
                  ...(table &&
                    live && {
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }),
                }}
              >
                {measure.label}
              </Box>
              {trend && <span className="topic-trend" />}
            </>
          )}
        </Box>
        {empty && (
          <Box sx={{ p: 2, ...small }}>No daily readings in this period</Box>
        )}
        {!empty &&
          topics.slice(0, limit).map((topic) => {
            const changed = !live || shownChange(topic.measure, measure.unit);
            // A topic still sorting its last 30 days reads greyed, with a
            // striped bar and "Sorting" where its value will be.
            const sorting = live && isSortingRow(topic);
            // One that couldn't sort holds nothing: muted, with no count.
            const unsorted = live && !sorting && isUnsorted(topic);
            // On live rows the change chip already says the topic got worse.
            const chips = shownChips(topic.chips, [
              ...(live && changed ? ["got_worse"] : []),
              ...(sorting ? ["sorting"] : []),
            ]);
            // The chip opens the explainer where a change is explained or
            // fits by timing. With filters on, a saved explanation opens
            // unfiltered and says so; with none saved it explains the
            // filtered units.
            const why =
              live && handoffs.whyOn && refOpens(topic.why)
                ? {
                    onWhy: () => handoffs.explain(topic),
                    whyTip: handoffs.filtered
                      ? filteredWhyTip(topic.why, model.unit_label?.many)
                      : seeWhyTip(topic.why),
                  }
                : {};
            const delta = changed && (
              <Delta
                reading={topic.measure}
                measure={measure}
                comparison={topic.comparison}
                compact={live}
                {...why}
              />
            );
            return (
              <Box
                key={topic.id}
                data-topic-row={topic.id}
                data-highlighted={highlight === topic.id ? "true" : undefined}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  "&:last-child": { border: 0 },
                  "&:hover": { bgcolor: "action.hover" },
                  [`&:hover .${ROW_MENU_CLASS}, &:focus-within .${ROW_MENU_CLASS}`]:
                    { opacity: 1 },
                  // The row of the attention card under the pointer.
                  ...(highlight === topic.id && { bgcolor: "action.hover" }),
                  // The row whose ⋯ menu is open stays marked while it is.
                  ...(menuFor === topic.id && { bgcolor: "action.selected" }),
                }}
              >
                <Box
                  component={RouterLink}
                  to={topicPath(topic)}
                  data-sorting={sorting ? "true" : undefined}
                  data-unsorted={unsorted ? "true" : undefined}
                  sx={{
                    ...grid,
                    py: 1,
                    flex: 1,
                    typography: "s1",
                    color:
                      sorting || unsorted ? "text.secondary" : "text.primary",
                    textDecoration: "none",
                    minHeight: 40,
                    "&:focus-visible": {
                      outline: "2px solid",
                      outlineOffset: -2,
                      outlineColor: "border.focus",
                    },
                  }}
                >
                  <Stack {...row} sx={{ minWidth: 0 }}>
                    {/* The design-system tooltip, as the bar segments
                        have: what the topic is and its share. */}
                    <Tooltip
                      title={nameTip(topic, model.unit_label?.many)}
                      arrow
                      describeChild
                      // Under the name, so the heading and the row above stay
                      // in sight; gone as soon as the pointer leaves it.
                      placement="bottom-start"
                      disableInteractive
                      enterDelay={400}
                    >
                      <Typography
                        variant="s1"
                        noWrap
                        data-testid="topic-row-name"
                        sx={{ fontWeight: 500 }}
                      >
                        {topic.name}
                      </Typography>
                    </Tooltip>
                    {chips.map((id) => (
                      <TopicChip
                        key={id}
                        id={id}
                        dense
                        live={live}
                        tip={rowChipTip(id, topic, model.unit_label?.many)}
                      />
                    ))}
                  </Stack>
                  {matrix ? (
                    <Cells
                      topic={topic}
                      days={days}
                      split={splits}
                      order={order}
                      compared={compared}
                      measurement={measured}
                      mode={measure}
                      max={cellMax}
                    />
                  ) : (
                    <>
                      {live && bars && (sorting || unsorted) ? (
                        // No count until its sorting finishes, and none for
                        // a topic that couldn't sort.
                        <Box
                          sx={right}
                          data-testid={
                            sorting ? "sorting-count" : "unsorted-count"
                          }
                        />
                      ) : live && bars ? (
                        <Tooltip
                          title={`${formatCount(topic.sessions)} ${model.unit_label?.many || "sessions"}`}
                          arrow
                          describeChild
                        >
                          <Box
                            data-testid="topic-row-count"
                            sx={{ ...right, color: "text.secondary" }}
                          >
                            {compactCount(topic.sessions)}
                          </Box>
                        </Tooltip>
                      ) : (
                        <Box sx={{ ...right, color: "text.secondary" }}>
                          {formatCount(topic.sessions)}
                        </Box>
                      )}
                      {table ? (
                        <>
                          <Box sx={right}>{formatPercent(topic.share)}</Box>
                          {model.basic ? (
                            <Box sx={right}>{formatCount(topic.users)}</Box>
                          ) : (
                            ["resolved", "escalated", "unresolved"].map(
                              (key) => (
                                <Box key={key} sx={right}>
                                  {formatCount(topic.outcomes?.[key])}
                                </Box>
                              ),
                            )
                          )}
                          <Box sx={right}>
                            {metric(topic.facts.cost?.per_session, "usd")}
                          </Box>
                        </>
                      ) : (
                        <Box className="topic-bar">
                          {sorting ? (
                            <SortingBar />
                          ) : model.basic ? (
                            <Box
                              role="img"
                              aria-label={`${formatCount(topic.sessions)} ${model.unit_label?.many || "sessions"}`}
                              sx={{
                                height: 12,
                                borderRadius: "3px",
                                overflow: "hidden",
                                display: "flex",
                                width: `${(100 * topic.sessions) / max}%`,
                                bgcolor: (t) => alpha(seriesColor(t, 0), 0.36),
                              }}
                            >
                              {measure.id === "error_share" &&
                                Number.isFinite(topic.measure.value) && (
                                  <Box
                                    sx={{
                                      ml: "auto",
                                      bgcolor: "status.danger.solid",
                                      width: `${100 * topic.measure.value}%`,
                                    }}
                                  />
                                )}
                            </Box>
                          ) : (
                            <OutcomeBar
                              topic={topic}
                              max={max}
                              onOpen={onOpen}
                              soft={live}
                              muted={live && !worsened(topic.measure, measure)}
                              labels={model.outcome_labels}
                              feel={feel}
                            />
                          )}
                        </Box>
                      )}
                      {sorting ? (
                        <Box sx={right}>
                          <TopicChip
                            id="sorting"
                            tip="Sorting the last 30 days into this topic"
                          />
                        </Box>
                      ) : live ? (
                        <Box
                          sx={{
                            display: "grid",
                            gridTemplateColumns: `minmax(0,1fr) ${slot}px`,
                            columnGap: "6px",
                            alignItems: "center",
                          }}
                        >
                          <Box sx={right}>
                            {metric(topic.measure.value, measure.unit)}
                          </Box>
                          <Box sx={{ display: "flex", minWidth: 0 }}>
                            {delta}
                          </Box>
                        </Box>
                      ) : (
                        <Stack
                          {...row}
                          justifyContent="flex-end"
                          flexWrap="wrap"
                          gap={0.5}
                        >
                          <span>
                            {metric(topic.measure.value, measure.unit)}
                          </span>
                          {delta}
                        </Stack>
                      )}
                      {trend && (
                        <Box className="topic-trend">
                          <TopicTrend sparkline={topic.sparkline} />
                        </Box>
                      )}
                    </>
                  )}
                </Box>
                <Box sx={{ width: 32, flexShrink: 0 }}>
                  {!model.subset && (
                    <TopicRowMenu
                      live={handoffs.live}
                      whyOn={handoffs.whyOn}
                      topic={topic}
                      busy={handoffs.busy}
                      askDenied={askDenied}
                      onOpen={onOpen}
                      onExplain={handoffs.explain}
                      onCheck={handoffs.check}
                      onReport={handoffs.report}
                      unitsWord={model.unit_label?.many}
                      onToggle={(open) => setMenuFor(open ? topic.id : null)}
                      sessionsLink={handoffs.sessions}
                      listName={handoffs.listName}
                      onEdit={handoffs.edit}
                      onHide={handoffs.hide}
                    />
                  )}
                </Box>
              </Box>
            );
          })}
        {!empty && bars && live && other && (
          <OtherRow
            other={other}
            max={max}
            model={model}
            grid={grid}
            slot={slot}
            tip={otherNote}
            feel={feel}
          />
        )}
        {!empty && bars && live && noProblem?.sessions > 0 && (
          <NothingToSortRow
            testId="no-problem-row"
            name="No problem"
            tip={`These ${model.unit_label?.many || "sessions"} went fine, so they are not on this tab`}
            counted={noProblem}
            max={max}
            grid={grid}
          />
        )}
        {!empty && bars && live && noFeeling && (
          <NothingToSortRow
            testId="no-feeling-row"
            name={noFeeling.name}
            tip={noFeeling.tip}
            counted={noFeeling}
            max={max}
            grid={grid}
          />
        )}
      </Box>
    </Box>
  );
}
TopicGrid.propTypes = {
  model: PropTypes.object.isRequired,
  topics: PropTypes.array.isRequired,
  view: PropTypes.string.isRequired,
  topicPath: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  handoffs: PropTypes.object.isRequired,
  askDenied: PropTypes.bool,
  limit: PropTypes.number.isRequired,
  // The topic whose attention card is under the pointer: its row is marked.
  highlight: PropTypes.string,
  // Live Topics: the sessions in none of the topics (otherRow), drawn after
  // them, and what they are.
  other: PropTypes.object,
  otherNote: PropTypes.string,
  // Where AI falls short: {sessions, share} with no problem, drawn under
  // the bars.
  noProblem: PropTypes.object,
  // How users feel: those whose user showed no feeling (noFeelingRow).
  noFeeling: PropTypes.object,
  // Live Table: the header sort ({key, direction, label}) the page holds,
  // so its Sort button names it, and where a header click sends it.
  tableSort: PropTypes.object,
  onTableSort: PropTypes.func,
  // How users feel: its bars are filled by feeling, as the design fills
  // that lens (overview.js:1974, 2735).
  feel: PropTypes.bool,
};

export function Results({ lens, releases, crossScope = null, ...props }) {
  const { topics, model, view } = props;
  const [limit, setLimit] = useState(pageSize);
  const bars = view === "bars" && !model.splits.length;
  // The live Table's heading carries the same outcome key as the bars, for
  // its small outcome bars (the design's table legend).
  const keyed =
    bars ||
    (view === "table" && model.source === "live" && !model.splits.length);
  const byMetric =
    model.splits.length > 0 ||
    ((view === "matrix" || view === "time") &&
      topics.some((t) => t.daily.some((d) => Number.isFinite(d.value))));
  const title =
    bars || view === "table"
      ? lens.name
      : byMetric
        ? model.measure.label
        : "Sessions per day";
  // A live split compares each group with the same topic overall, and
  // colours it red or green only on a measure with a better direction.
  const compared = model.source === "live" && model.splits.length > 0;
  const toned = compared && model.measure.higher_is_better != null;
  // Live Over time is the design's grid of small charts, one per topic.
  const smallMultiples =
    view === "time" && model.source === "live" && !model.splits.length;
  // The live Heatmap is the design's requests × failures, on the two
  // built-in groupings it crosses.
  const crossed =
    view === "matrix" &&
    model.source === "live" &&
    !model.splits.length &&
    Boolean(crossScope) &&
    ["want", "short"].includes(lens.id);
  const heading = crossed ? (
    <Typography component="h2" sx={titleStyle}>
      Which requests hit which failures
    </Typography>
  ) : smallMultiples ? (
    // Each card draws the measure over the server's 14 days.
    <Typography component="h2" sx={titleStyle}>
      {model.measure.label} · 14 days
    </Typography>
  ) : (
    <Typography component="h2" sx={titleStyle}>
      {title} · {topicsCount(topics, model.source === "live")}
    </Typography>
  );
  return (
    <Box sx={panel}>
      <Stack
        {...row}
        flexWrap="wrap"
        justifyContent="space-between"
        sx={{
          px: 2,
          py: 1.5,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {toned ? (
          <Box sx={{ minWidth: 0 }}>
            {heading}
            <Box sx={small}>
              Each cell is one group. Red is worse than the same topic overall
              (All), green better.
            </Box>
          </Box>
        ) : (
          heading
        )}
        {toned && <SplitLegend />}
        {keyed && (
          <Box sx={{ maxWidth: "100%", overflowX: "auto" }}>
            {model.basic ? (
              <Stack {...row} sx={{ ...small, whiteSpace: "nowrap" }}>
                <Box
                  sx={{
                    height: 8,
                    width: 8,
                    borderRadius: "2px",
                    bgcolor: (t) => alpha(seriesColor(t, 0), 0.45),
                  }}
                />
                <span>
                  {model.measure.id === "error_share" ? "No error" : "Volume"}
                </span>
                {model.measure.id === "error_share" && (
                  <>
                    <Box
                      sx={{
                        height: 8,
                        width: 8,
                        borderRadius: "2px",
                        bgcolor: "status.danger.solid",
                      }}
                    />
                    <span>Hit an error</span>
                  </>
                )}
              </Stack>
            ) : (
              <OutcomeLegend
                // Its shares are of every session drawn, Other's too.
                topics={
                  props.other?.outcomes ? [...topics, props.other] : topics
                }
                soft={model.source === "live"}
                live={model.source === "live"}
                labels={model.outcome_labels}
                feel={model.source === "live" && lens.id === "feel"}
                feelings={model.feelings}
              />
            )}
          </Box>
        )}
        {!bars && !crossed && view !== "table" && !model.splits.length && (
          <Box sx={small}>
            {smallMultiples
              ? `Line: ${model.measure.label.toLowerCase()} a day · bars: ${model.unit_label?.many || "sessions"} a day · UTC`
              : model.source === "live"
                ? "Daily counts · UTC"
                : "Up to 14 days · UTC"}
          </Box>
        )}
      </Stack>
      {crossed ? (
        <LiveCrossView
          scope={crossScope}
          unit={model.unit}
          units={model.unit_label?.many}
          labels={model.outcome_labels}
          topicPath={props.topicPath}
        />
      ) : smallMultiples ? (
        <LiveTimeGrid
          topics={topics.slice(0, limit)}
          measure={model.measure}
          topicPath={props.topicPath}
          comparison={model.compare?.label}
          units={model.unit_label?.many}
          projectId={props.projectId}
        />
      ) : (
        <>
          {view === "time" && !model.splits.length && (
            <TopicTimeline
              topics={topics}
              measure={model.measure}
              releases={releases}
            />
          )}
          {view === "time" && !model.splits.length && byMetric && (
            <Typography component="h3" sx={{ ...titleStyle, px: 2, py: 1.5 }}>
              Sessions per day
            </Typography>
          )}
          <TopicGrid
            {...props}
            limit={limit}
            feel={model.source === "live" && lens.id === "feel"}
          />
        </>
      )}
      {limit < topics.length && (
        <Button
          fullWidth
          size="small"
          onClick={() => setLimit(limit + pageSize)}
        >
          Show more topics
        </Button>
      )}
    </Box>
  );
}
Results.propTypes = {
  ...TopicGrid.propTypes,
  limit: PropTypes.number,
  lens: PropTypes.object.isRequired,
  /** The project's releases in the window, for the Over time chart. */
  releases: PropTypes.array,
  /** {project_id, start, end, filters}: the live Heatmap's scope. */
  crossScope: PropTypes.object,
  /** The project, whose changes marked as expected Over time notes. */
  projectId: PropTypes.string,
};

export function ExploreTiles({ topics, onView, views, sectionRef }) {
  const theme = useTheme();
  const samples = topics.slice(0, 5);
  const max = Math.max(1, ...samples.map((t) => t.sessions));
  return (
    <Box
      ref={sectionRef}
      component="section"
      tabIndex={-1}
      sx={{ scrollMarginTop: 12, outline: 0 }}
    >
      <Typography component="h2" sx={{ ...titleStyle, mb: 1.25 }}>
        More views
      </Typography>
      <Box
        sx={{
          display: "grid",
          gap: 1.5,
          gridTemplateColumns: {
            xs: "repeat(2,minmax(0,1fr))",
            md: "repeat(4,minmax(0,1fr))",
          },
        }}
      >
        {views
          .filter((v) => v.id !== "bars")
          .map((v) => (
            <ButtonBase
              key={v.id}
              onClick={() => onView(v.id)}
              sx={{
                ...panel,
                p: 1.5,
                display: "block",
                textAlign: "left",
                "&:hover,&.Mui-focusVisible": { borderColor: "border.focus" },
              }}
            >
              <Stack {...row} justifyContent="space-between" sx={titleStyle}>
                {v.label}
                <span>↗</span>
              </Stack>
              <Box
                component="svg"
                aria-hidden="true"
                viewBox="0 0 220 80"
                sx={{ width: "100%", height: 82, display: "block", mt: 1 }}
              >
                {samples.map((t, i) => {
                  const color = seriesColor(theme, i);
                  if (v.id === "map")
                    return (
                      <g key={t.id}>
                        {Array.from(
                          { length: Math.ceil((t.sessions / max) * 32) },
                          (_, k) => (
                            <circle
                              key={k}
                              cx={
                                28 +
                                i * 40 +
                                Math.cos(2.4 * k) * Math.sqrt(k) * 3.8
                              }
                              cy={
                                39 +
                                Math.sin(i * 4) * 16 +
                                Math.sin(2.4 * k) * Math.sqrt(k) * 3.8
                              }
                              r="2.1"
                              fill={color}
                              opacity=".72"
                            />
                          ),
                        )}
                      </g>
                    );
                  if (v.id === "time")
                    return (
                      <g key={t.id} transform={`translate(4 ${4 + i * 15})`}>
                        {t.sparkline.slice(-14).map((p, k, a) => (
                          <rect
                            key={p.date}
                            x={(210 * k) / a.length}
                            y={
                              12 -
                              (12 * p.value) /
                                Math.max(1, ...a.map((d) => d.value))
                            }
                            width={Math.max(1, 210 / a.length - 2)}
                            height={
                              (12 * p.value) /
                              Math.max(1, ...a.map((d) => d.value))
                            }
                            fill={color}
                            rx="1"
                          />
                        ))}
                      </g>
                    );
                  if (v.id === "matrix")
                    return (
                      <g key={t.id}>
                        {t.sparkline.slice(-12).map((p, k, a) => (
                          <rect
                            key={p.date}
                            x={5 + (210 * k) / a.length}
                            y={4 + i * 15}
                            width={210 / a.length - 3}
                            height={12}
                            rx={2}
                            fill={seriesColor(theme, 0)}
                            opacity={
                              0.08 +
                              (0.82 * p.value) /
                                Math.max(1, ...a.map((d) => d.value))
                            }
                          />
                        ))}
                      </g>
                    );
                  // The Table: each topic by its sessions, and nothing drawn
                  // for the columns this tile has no numbers of.
                  return (
                    <rect
                      key={t.id}
                      x="5"
                      y={8 + 15 * i}
                      width={(210 * t.sessions) / max}
                      height="5"
                      rx="2"
                      fill={theme.palette.text.disabled}
                    />
                  );
                })}
              </Box>
            </ButtonBase>
          ))}
      </Box>
    </Box>
  );
}
ExploreTiles.propTypes = {
  topics: PropTypes.array.isRequired,
  onView: PropTypes.func.isRequired,
  views: PropTypes.array.isRequired,
  sectionRef: PropTypes.object.isRequired,
};
