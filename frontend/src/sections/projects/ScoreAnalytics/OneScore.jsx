import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, MenuItem, TextField, Typography } from "@mui/material";
import { format, isSameYear } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import { paths } from "src/routes/paths";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { dsRadius } from "src/theme/ds-tokens";
import CompareScores from "./CompareScores";
import ScoreTrend from "./ScoreTrend";
import { scoreBars, trendSlots } from "./scoreBars";
import { markColor, quietMarkColor } from "./scoreColors";
import { barAnswer, itemHref, openLinks } from "./scoreLinks";
import {
  Hint,
  ItemsInText,
  OPENS_SX,
  OpensItems,
  ShareLine,
  TEXT_LINK_SX,
} from "./scoreParts";
import {
  SOURCE_LABELS,
  agreementText,
  answerName,
  answerSentence,
  changeSentence,
  measureName,
  measureValue,
  percent,
  plural,
  worstAnswer,
} from "./scoreText";

// One score in full: the answer in a sentence, how the answers spread, day by
// day, who scored, whether they agree and where they differ, what they wrote.
// Every number opens the traces, spans or sessions it counts.

const text12 = { fontSize: 12, lineHeight: "18px" };
const NUM = { fontVariantNumeric: "tabular-nums" };
const ROW_SX = {
  display: "grid",
  alignItems: "center",
  columnGap: 1.25,
  minHeight: 28,
  width: "calc(100% + 12px)",
  px: 0.75,
  mx: -0.75,
  boxSizing: "border-box",
};
const SHOWN_DIFFERENCES = 5;
const SHOWN_PEOPLE = 8;
const SHOWN_WRITTEN = 5;

/** Whether the server can set two scores against each other: two numbers
 * (stars are), or two of the same kind of answers. */
const comparable = (a, b) =>
  a.type !== "text" &&
  (a.type === b.type ||
    [a, b].every(({ type }) => type === "numeric" || type === "star"));

const dayAndTime = (at) => {
  const date = new Date(at);
  return format(
    date,
    isSameYear(date, new Date()) ? "d MMM, HH:mm" : "d MMM yyyy",
  );
};

function Part({ title, children, sx }) {
  return (
    <Box
      component="section"
      aria-label={typeof title === "string" ? title : undefined}
      sx={{ px: 2, pt: 1.5, pb: 2, minWidth: 0, ...sx }}
    >
      <Typography
        component="h2"
        sx={{ fontSize: 13, lineHeight: "18px", fontWeight: 600, mb: 1 }}
      >
        {title}
      </Typography>
      {children}
    </Box>
  );
}
Part.propTypes = {
  title: PropTypes.node,
  children: PropTypes.node,
  sx: PropTypes.object,
};

function ShowMore({ open, onClick, children }) {
  return (
    <Button
      size="small"
      onClick={onClick}
      aria-expanded={open}
      sx={{ mt: 0.5, ml: -0.75, px: 0.75, color: "text.link" }}
    >
      {children}
    </Button>
  );
}
ShowMore.propTypes = {
  open: PropTypes.bool,
  onClick: PropTypes.func,
  children: PropTypes.node,
};

function Answers({ report, scale, linksOf }) {
  const { distribution } = report;
  const { label } = distribution;
  const bars = scoreBars({ ...report, scale });
  const top = Math.max(...bars.map((bar) => bar.count), 1);
  return (
    <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
      {bars.map((bar) => {
        const said = `${bar.name}: ${plural(bar.count, "answer")}`;
        return (
          <Box component="li" key={bar.key}>
            <OpensItems
              links={linksOf(bar.items, {
                answer: barAnswer(label.type, bar.bar),
              })}
              label={said}
              data-testid="score-bar"
              sx={{
                ...ROW_SX,
                gridTemplateColumns:
                  "minmax(92px, 0.5fr) minmax(0, 1fr) 40px 48px",
              }}
            >
              <OverflowTooltip title={bar.name}>
                <Typography noWrap sx={{ ...text12, ...NUM }}>
                  {bar.name}
                </Typography>
              </OverflowTooltip>
              <Box
                sx={{
                  height: 12,
                  width: `${(bar.count / top) * 100}%`,
                  minWidth: bar.count ? 2 : 0,
                  borderRadius: `${dsRadius.xs}px ${dsRadius.sm}px ${dsRadius.sm}px ${dsRadius.xs}px`,
                  bgcolor:
                    bar.isHeadline || distribution.kind === "numeric"
                      ? markColor
                      : quietMarkColor,
                }}
              />
              <Typography sx={{ ...text12, ...NUM, textAlign: "right" }}>
                {bar.count.toLocaleString()}
              </Typography>
              <Typography
                sx={{
                  ...text12,
                  ...NUM,
                  textAlign: "right",
                  color: "text.tertiary",
                  whiteSpace: "nowrap",
                }}
              >
                {bar.count ? percent(bar.share) : ""}
              </Typography>
            </OpensItems>
          </Box>
        );
      })}
    </Box>
  );
}
Answers.propTypes = {
  report: PropTypes.object.isRequired,
  scale: PropTypes.object,
  linksOf: PropTypes.func.isRequired,
};

const giverName = (entry) =>
  entry.score_source === "human"
    ? entry.name || "Someone no longer here"
    : SOURCE_LABELS[entry.score_source] ?? entry.score_source;

function Givers({ report, scale, linksOf }) {
  const [all, setAll] = useState(false);
  const { distribution, details } = report;
  const { people, people_total: total } = details;
  const measured = distribution.kind !== "text";
  const isShare = distribution.kind === "categorical";
  const shown = all ? people : people.slice(0, SHOWN_PEOPLE);
  const columns = !measured
    ? "minmax(0, 1fr) 48px"
    : isShare
      ? {
          xs: "minmax(0, 1fr) 72px 48px",
          sm: "minmax(0, 1.2fr) 72px minmax(60px, 0.8fr) 48px",
        }
      : "minmax(0, 1fr) 72px 48px";
  return (
    <>
      <Box
        aria-hidden
        sx={{ ...ROW_SX, minHeight: 20, gridTemplateColumns: columns }}
      >
        <span />
        {measured && (
          <Typography noWrap variant="caption" sx={{ color: "text.tertiary" }}>
            {measureName(distribution, details.headline.category)}
          </Typography>
        )}
        {isShare && (
          <Box component="span" sx={{ display: { xs: "none", sm: "block" } }} />
        )}
        <Typography
          variant="caption"
          sx={{ color: "text.tertiary", textAlign: "right" }}
        >
          Scores
        </Typography>
      </Box>
      <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {shown.map((entry) => {
          const name = giverName(entry);
          const value = measured
            ? measureValue(distribution, entry.value, scale)
            : "";
          const isHuman = entry.score_source === "human";
          return (
            <Box
              component="li"
              key={`${entry.score_source}-${entry.annotator_id ?? ""}`}
            >
              <OpensItems
                links={linksOf(entry.items, {
                  source: entry.score_source,
                  ...(isHuman && {
                    person: { id: entry.annotator_id, name: entry.name },
                  }),
                })}
                label={`${name}: ${plural(entry.n, "score")}${
                  measured
                    ? `, ${measureName(
                        distribution,
                        details.headline.category,
                      ).toLowerCase()} ${value}`
                    : ""
                }`}
                data-testid="score-giver"
                sx={{ ...ROW_SX, gridTemplateColumns: columns }}
              >
                <OverflowTooltip title={name}>
                  <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
                    {name}
                  </Typography>
                </OverflowTooltip>
                {measured && (
                  <Typography sx={{ ...text12, ...NUM }}>{value}</Typography>
                )}
                {isShare && (
                  <Box sx={{ display: { xs: "none", sm: "block" } }}>
                    <ShareLine share={entry.value} height={6} />
                  </Box>
                )}
                <Typography
                  sx={{
                    ...text12,
                    ...NUM,
                    textAlign: "right",
                    color: "text.tertiary",
                  }}
                >
                  {entry.n.toLocaleString()}
                </Typography>
              </OpensItems>
            </Box>
          );
        })}
      </Box>
      {people.length > SHOWN_PEOPLE && (
        <ShowMore open={all} onClick={() => setAll((value) => !value)}>
          {all
            ? "Show fewer"
            : `Show ${total > people.length ? `the first ${people.length} of ${total}` : `all ${total}`}`}
        </ShowMore>
      )}
    </>
  );
}
Givers.propTypes = Answers.propTypes;

/** One listed trace, span or session: what it was about. */
export function ItemTitle({ item }) {
  const id = item.trace_id || item.session_id || item.span_id || "";
  const kind =
    item.source_type === "trace_session"
      ? "Session"
      : item.source_type === "observation_span"
        ? "Span"
        : "Trace";
  return (
    <OverflowTooltip title={item.title || id}>
      <Typography noWrap sx={text12}>
        {item.title || `${kind} ${id.slice(0, 8)}`}
      </Typography>
    </OverflowTooltip>
  );
}
ItemTitle.propTypes = { item: PropTypes.object.isRequired };

/** Answers below their trace where the part is narrow: on a phone, and where
 * the page first has two columns. */
const stackedOr = (stacked, inline) => ({
  xs: stacked,
  sm: inline,
  md: stacked,
  lg: inline,
});

function Differences({ projectId, report, scale }) {
  const [all, setAll] = useState(false);
  const { label } = report.distribution;
  const { differences, differ } = report.details.reviewers;
  if (!differences.length) return null;
  const shown = all ? differences : differences.slice(0, SHOWN_DIFFERENCES);
  return (
    <>
      <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {shown.map((entry, index) => (
          <Box
            component="li"
            // eslint-disable-next-line react/no-array-index-key
            key={index}
            sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
          >
            <Box
              component={RouterLink}
              to={itemHref(projectId, entry.item, entry.at) ?? ""}
              data-testid="score-difference"
              sx={{
                ...OPENS_SX,
                ...ROW_SX,
                minHeight: 34,
                py: 0.5,
                gridTemplateColumns: stackedOr(
                  "minmax(0, 1fr) 44px",
                  "minmax(160px, 1fr) minmax(0, max-content) 44px",
                ),
                rowGap: 0.5,
              }}
            >
              <Box sx={{ minWidth: 0, gridColumn: 1, gridRow: 1 }}>
                <ItemTitle item={entry.item} />
              </Box>
              <Typography
                variant="caption"
                sx={{
                  color: "text.tertiary",
                  whiteSpace: "nowrap",
                  textAlign: "right",
                  gridColumn: stackedOr(2, 3),
                  gridRow: 1,
                }}
              >
                {format(new Date(entry.at), "d MMM")}
              </Typography>
              <Box
                sx={{
                  display: "flex",
                  flexWrap: "wrap",
                  gap: 0.5,
                  justifyContent: stackedOr("flex-start", "flex-end"),
                  gridColumn: stackedOr("1 / 3", 2),
                  gridRow: stackedOr(2, 1),
                }}
              >
                {entry.answers.map((answer) => (
                  <Box
                    key={answer.annotator_id}
                    component="span"
                    sx={{
                      ...text12,
                      px: 0.75,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: `${dsRadius.sm}px`,
                      whiteSpace: "nowrap",
                      color: "text.secondary",
                    }}
                  >
                    {(answer.name || "Someone").split(" ")[0]}{" "}
                    <Box
                      component="span"
                      sx={{ color: "text.primary", fontWeight: 600 }}
                    >
                      {answerName(label.type, answer, scale)}
                    </Box>
                  </Box>
                ))}
              </Box>
            </Box>
          </Box>
        ))}
      </Box>
      {differences.length > SHOWN_DIFFERENCES && (
        <ShowMore open={all} onClick={() => setAll((value) => !value)}>
          {all
            ? "Show fewer"
            : differ > differences.length
              ? `Show ${differences.length} of the ${differ.toLocaleString()} they differ on`
              : `Show all ${differ} they differ on`}
        </ShowMore>
      )}
    </>
  );
}
Differences.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
  scale: PropTypes.object,
};

function Agreement({ projectId, report, scale }) {
  const { reviewers } = report.details;
  const { verdict, text, hint } = agreementText(
    reviewers,
    report.distribution,
    scale,
  );
  return (
    <Part title="Do they agree?">
      <Typography
        sx={{
          ...text12,
          color: "text.secondary",
          mb: 1,
          maxWidth: "72ch",
          textWrap: "pretty",
        }}
      >
        {verdict && (
          <>
            <Hint title={hint} sx={{ color: "text.primary", fontWeight: 600 }}>
              {verdict}
            </Hint>{" "}
          </>
        )}
        {text}
        {!reviewers.n && (
          <>
            {" "}
            An{" "}
            <Box
              component={RouterLink}
              to={paths.dashboard.annotations.queues}
              sx={TEXT_LINK_SX}
            >
              annotation queue
            </Box>{" "}
            can hand the same traces to several people.
          </>
        )}
      </Typography>
      <Differences projectId={projectId} report={report} scale={scale} />
    </Part>
  );
}
Agreement.propTypes = Differences.propTypes;

function Written({ projectId, report, scale }) {
  const [all, setAll] = useState(false);
  const { distribution, details } = report;
  const { written } = details;
  const isText = distribution.kind === "text";
  if (!written.length) return null;
  const shown = all ? written : written.slice(0, isText ? 10 : SHOWN_WRITTEN);
  return (
    <Part title={isText ? "Latest answers" : "Latest comments"}>
      <Box component="ul" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {shown.map((entry, index) => {
          const who =
            entry.score_source === "human"
              ? entry.name || "Someone no longer here"
              : entry.score_source === "end_user"
                ? "End user"
                : SOURCE_LABELS[entry.score_source] ?? entry.score_source;
          return (
            <Box
              component="li"
              // eslint-disable-next-line react/no-array-index-key
              key={index}
              sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
            >
              <Box
                component={RouterLink}
                to={itemHref(projectId, entry.item, entry.at) ?? ""}
                data-testid="score-written"
                sx={{
                  ...OPENS_SX,
                  ...ROW_SX,
                  py: 0.75,
                  alignItems: "baseline",
                  rowGap: 0.25,
                  gridTemplateColumns: {
                    xs: "minmax(0, 1fr) auto",
                    md: "minmax(0, 1.4fr) minmax(0, 1fr) 180px 92px",
                  },
                }}
              >
                <Typography
                  sx={{
                    ...text12,
                    gridColumn: { xs: "1 / 3", md: "auto" },
                    overflowWrap: "anywhere",
                    display: "-webkit-box",
                    WebkitLineClamp: 4,
                    WebkitBoxOrient: "vertical",
                    overflow: "hidden",
                  }}
                >
                  {entry.text}
                </Typography>
                <Box
                  sx={{
                    minWidth: 0,
                    color: "text.tertiary",
                    gridColumn: { xs: "1 / 3", md: "auto" },
                  }}
                >
                  <ItemTitle item={entry.item} />
                </Box>
                <Typography noWrap sx={{ ...text12, color: "text.secondary" }}>
                  {who}
                  {!isText && (
                    <>
                      ,{" "}
                      <Box
                        component="span"
                        sx={{ color: "text.primary", fontWeight: 500 }}
                      >
                        {answerName(
                          distribution.label.type,
                          entry,
                          scale,
                        ).toLowerCase()}
                      </Box>
                    </>
                  )}
                </Typography>
                <Typography
                  noWrap
                  sx={{
                    ...text12,
                    ...NUM,
                    color: "text.tertiary",
                    textAlign: "right",
                  }}
                >
                  {dayAndTime(entry.at)}
                </Typography>
              </Box>
            </Box>
          );
        })}
      </Box>
      {written.length > shown.length || all ? (
        <ShowMore open={all} onClick={() => setAll((value) => !value)}>
          {all ? "Show fewer" : `Show the latest ${written.length}`}
        </ShowMore>
      ) : null}
    </Part>
  );
}
Written.propTypes = Differences.propTypes;

export default function OneScore({
  projectId,
  report,
  source,
  labels,
  compareId,
  onCompare,
  now,
}) {
  const { distribution, details, window } = report;
  const { label } = distribution;
  const { scale } = details;
  const linksOf = useMemo(
    () => (items, given) =>
      openLinks(
        projectId,
        label,
        items,
        {
          from: window.start,
          to: window.end,
          source: source || undefined,
          ...given,
        },
        now,
      ),
    [projectId, label, window.start, window.end, source, now],
  );
  const full = { ...report, scale };
  const worst = worstAnswer(full);
  const worstLinks =
    worst &&
    linksOf(
      (distribution.kind === "categorical"
        ? distribution.category_items
        : distribution.bucket_items)?.[worst.index],
      {
        answer: barAnswer(
          label.type,
          distribution.kind === "categorical"
            ? { value: distribution.categories[worst.index].value }
            : { lower: distribution.buckets[worst.index].lower },
        ),
      },
    );
  const trend = trendSlots(report.trend, {
    step: report.trend_step,
    window,
    now,
  });
  const measure = measureName(distribution, details.headline.category);
  const isText = distribution.kind === "text";
  // Those that can be compared (the server pairs the scores of traces and of
  // spans), and the one the address names if it cannot.
  const isPaired = details.items.traces + details.items.spans > 0;
  const others = labels.filter(
    (item) =>
      item.id !== label.id &&
      ((isPaired && comparable(item, label)) || item.id === compareId),
  );
  const whoScored = (
    <Part title="Who scored">
      <Givers report={report} scale={scale} linksOf={linksOf} />
    </Part>
  );
  const written = (
    <Written projectId={projectId} report={report} scale={scale} />
  );

  return (
    <>
      <Box sx={{ mb: 2, maxWidth: "76ch" }}>
        <Typography
          component="h1"
          variant="title_md"
          sx={{ textWrap: "balance" }}
        >
          {answerSentence(full)}
        </Typography>
        <Typography
          component="p"
          sx={{
            fontSize: 13,
            lineHeight: "20px",
            mt: 0.5,
            color: "text.secondary",
            textWrap: "pretty",
          }}
        >
          {changeSentence(full)}{" "}
          {worst && worstLinks.length > 0 && (
            <>
              {worst.text} <ItemsInText links={worstLinks} />.
            </>
          )}
          {!worst && (
            <>
              On <ItemsInText links={linksOf(details.items, {})} />.
            </>
          )}
        </Typography>
      </Box>
      {/* The lines between the parts are the gaps. */}
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "minmax(0, 1fr)",
          gap: "1px",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: `${dsRadius.lg}px`,
          bgcolor: "divider",
          overflow: "hidden",
          "& section": { bgcolor: "background.paper" },
        }}
      >
        {isText && written}
        {/* Two by two, so what is said about the answers lines up with what is
            said about the people. */}
        <Box
          sx={{
            display: "grid",
            gap: "1px",
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              md: "minmax(0, 5fr) minmax(0, 7fr)",
            },
          }}
        >
          {!isText && (
            <Part
              title={distribution.kind === "numeric" ? "Spread" : "Answers"}
            >
              <Answers report={report} scale={scale} linksOf={linksOf} />
              {distribution.categories_truncated && (
                <Typography
                  variant="caption"
                  sx={{ color: "text.tertiary", display: "block", mt: 0.5 }}
                >
                  Only the {distribution.categories.length} most frequent values
                  are shown; rarer values are left out.
                </Typography>
              )}
            </Part>
          )}
          {isText && whoScored}
          <Part
            title={`${measure}, ${report.trend_step} by ${report.trend_step}`}
            sx={{ display: "flex", flexDirection: "column" }}
          >
            <ScoreTrend report={{ ...report, trend }} linksOf={linksOf} />
          </Part>
          {!isText && whoScored}
          {details.reviewers && (
            <Agreement projectId={projectId} report={report} scale={scale} />
          )}
        </Box>
        {!isText && written}
        {others.length > 0 && (
          <Part title="Against another score">
            <TextField
              select
              size="small"
              label="Compare with"
              value={
                others.some((item) => item.id === compareId) ? compareId : ""
              }
              onChange={(event) => onCompare(event.target.value)}
              sx={{ minWidth: 220, mb: 1.5 }}
              SelectProps={{ displayEmpty: true }}
              InputLabelProps={{ shrink: true }}
            >
              <MenuItem value="">No comparison</MenuItem>
              {others.map((item) => (
                <MenuItem key={item.id} value={item.id}>
                  {item.name}
                </MenuItem>
              ))}
            </TextField>
            <CompareScores
              projectId={projectId}
              label={label}
              agreement={report.agreement}
              at={window.end}
            />
          </Part>
        )}
      </Box>
    </>
  );
}
OneScore.propTypes = {
  projectId: PropTypes.string,
  report: PropTypes.object.isRequired,
  source: PropTypes.string,
  labels: PropTypes.array.isRequired,
  compareId: PropTypes.string,
  onCompare: PropTypes.func.isRequired,
  now: PropTypes.number,
};
