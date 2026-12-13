import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import { seriesColor } from "src/theme/data-colors";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar, { OutcomeLegend } from "./OutcomeBars";
import TopicRowMenu, { ROW_MENU_CLASS } from "./TopicRowMenu";
import TopicTrend from "./TopicTrend";
import TopicTimeline from "./TopicTimeline";
import { metric, shortDay } from "./exploreModel";
import { Delta, TopicChip, panel, titleStyle } from "./TopicAttention";
import {
  compactCount,
  shownChips,
  strongChange,
  worsened,
} from "./live/liveModel";

const row = { direction: "row", alignItems: "center", gap: 1 };
const small = { typography: "s1", fontSize: 11, color: "text.secondary" };
const right = { textAlign: "right", whiteSpace: "nowrap" };
const pageSize = 50;

function Cells({ topic, days, measurement, mode, max, split }) {
  const theme = useTheme();
  const trend = new Map(topic.sparkline.map((p) => [p.date, p.value]));
  const readings = new Map(topic.daily.map((p) => [p.date, p.value]));
  const items = split.length
    ? topic.cells
    : days.map((date) => ({
        n: trend.get(date) ?? 0,
        value: measurement ? readings.get(date) : trend.get(date),
      }));
  return items.map((cell, i) => {
    const unit = split.length || measurement ? mode.unit : "count";
    const value = cell?.value;
    const known = Number.isFinite(value);
    const level = known ? Math.min(1, Math.max(0, value / (max || 1))) : 0;
    const label = split.length ? split[i] : shortDay(days[i]);
    const body = metric(value, unit);
    const tip = cell?.tooFew
      ? `${label} · Too few observations`
      : `${label} · ${body}${cell?.n != null && unit !== "count" ? ` · ${cell.n} sessions` : ""}`;
    return (
      <Box
        key={i}
        title={tip}
        aria-label={tip}
        sx={{
          py: 0.5,
          textAlign: "center",
          borderRadius: "3px",
          fontSize: 11,
          bgcolor: known
            ? alpha(seriesColor(theme, 0), 0.04 + 0.35 * level)
            : "action.hover",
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
};

function TopicGrid({
  model,
  topics,
  view,
  topicPath,
  onOpen,
  handoffs,
  askDenied,
  limit,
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
  const max = Math.max(1, ...topics.map((t) => t.sessions));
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
  const labels = split ? splits : days.map(shortDay);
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
          ? "minmax(180px,2fr) 78px 68px 85px 105px 115px"
          : "minmax(180px,2fr) 78px 68px 85px 85px 100px 88px 115px"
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
  return (
    <Box sx={{ overflowX: "auto" }}>
      <Box
        sx={{ minWidth: matrix ? 210 + labels.length * 68 : table ? 940 : 0 }}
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
                sx={{ textAlign: "center", fontSize: 11 }}
              >
                {label}
              </Typography>
            ))
          ) : (
            <>
              <Box sx={right}>{model.unit_label?.many || "Sessions"}</Box>
              {table ? (
                <>
                  {[
                    "Share",
                    ...(model.basic
                      ? ["Users"]
                      : ["Resolved", "Escalated", "Unresolved"]),
                    "Cost / session",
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
                sx={{
                  textAlign: "right",
                  overflowWrap: "anywhere",
                  ...(live && { pr: `${slot + 6}px` }),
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
            const strong = !live || strongChange(topic.measure, measure.unit);
            // On live rows the change chip already says the topic got worse.
            const chips = shownChips(
              topic.chips,
              live && strong ? ["got_worse"] : [],
            );
            const delta = strong && (
              <Delta
                reading={topic.measure}
                measure={measure}
                comparison={topic.comparison}
                compact={live}
              />
            );
            return (
              <Box
                key={topic.id}
                sx={{
                  display: "flex",
                  alignItems: "center",
                  borderBottom: "1px solid",
                  borderColor: "divider",
                  "&:last-child": { border: 0 },
                  "&:hover": { bgcolor: "action.hover" },
                  [`&:hover .${ROW_MENU_CLASS}, &:focus-within .${ROW_MENU_CLASS}`]:
                    { opacity: 1 },
                }}
              >
                <Box
                  component={RouterLink}
                  to={topicPath(topic)}
                  sx={{
                    ...grid,
                    py: 1,
                    flex: 1,
                    typography: "s1",
                    color: "text.primary",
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
                    <Typography
                      variant="s1"
                      noWrap
                      title={topic.name}
                      sx={{ fontWeight: 500 }}
                    >
                      {topic.name}
                    </Typography>
                    {chips.map((id) => (
                      <TopicChip key={id} id={id} dense />
                    ))}
                  </Stack>
                  {matrix ? (
                    <Cells
                      topic={topic}
                      days={days}
                      split={splits}
                      measurement={measured}
                      mode={measure}
                      max={cellMax}
                    />
                  ) : (
                    <>
                      {live && bars ? (
                        <Box
                          sx={{ ...right, color: "text.secondary" }}
                          title={`${formatCount(topic.sessions)} ${model.unit_label?.many || "sessions"}`}
                        >
                          {compactCount(topic.sessions)}
                        </Box>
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
                          {model.basic ? (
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
                            />
                          )}
                        </Box>
                      )}
                      {live ? (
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
                    />
                  )}
                </Box>
              </Box>
            );
          })}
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
};

export function Results({ lens, ...props }) {
  const { topics, model, view } = props;
  const [limit, setLimit] = useState(pageSize);
  const bars = view === "bars" && !model.splits.length;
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
        <Typography component="h2" sx={titleStyle}>
          {title} · {formatCount(topics.length)}{" "}
          {topics.length === 1 ? "topic" : "topics"}
        </Typography>
        {bars && (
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
              <OutcomeLegend topics={topics} soft={model.source === "live"} />
            )}
          </Box>
        )}
        {!bars && view !== "table" && !model.splits.length && (
          <Box sx={small}>
            {model.source === "live"
              ? "Daily counts · UTC"
              : "Up to 14 days · UTC"}
          </Box>
        )}
      </Stack>
      {view === "time" && !model.splits.length && (
        <TopicTimeline topics={topics} measure={model.measure} />
      )}
      {view === "time" && !model.splits.length && byMetric && (
        <Typography component="h3" sx={{ ...titleStyle, px: 2, py: 1.5 }}>
          Sessions per day
        </Typography>
      )}
      <TopicGrid {...props} limit={limit} />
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
                  return (
                    <g key={t.id}>
                      <rect
                        x="5"
                        y={8 + 15 * i}
                        width={32 + (78 * t.sessions) / max}
                        height="5"
                        rx="2"
                        fill={theme.palette.text.disabled}
                      />
                      {[130, 164, 198].map((x) => (
                        <rect
                          key={x}
                          x={x}
                          y={8 + 15 * i}
                          width="18"
                          height="5"
                          rx="2"
                          fill={theme.palette.divider}
                        />
                      ))}
                    </g>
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
