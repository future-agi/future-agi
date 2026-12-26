import React, { useRef, useState } from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { format, isSameYear } from "date-fns";
import { FEW_ANSWERS, barHeights, trendModel } from "./scoreBars";
import { faintMarkColor, markColor, quietMarkColor } from "./scoreColors";
import { ItemsInText, OpensItems, useOneTabStop } from "./scoreParts";
import { NUM, text12 } from "./ScorePart";
import {
  beforeText,
  list,
  measureName,
  measureValue,
  number,
  plural,
} from "./scoreText";

// The headline day by day (or week by week), with how many answers each day
// had under it, and the period before as a dashed line. Single days of few
// answers swing by chance: they are drawn faint, the line holds the week up to
// each and says at its end what the last one says, and only a day that chance
// does not explain is marked.
// Each day is a link as tall as the chart, to what was scored that day; with
// a finger, sliding along the chart names the day and its link below it. The
// chart is as tall as its place, within reason.

const PLOT = { min: 132, max: 260 };
const VOLUME = 26;
const GAP = 8;
const AXIS = 44;
/** Room at the right for what the line says at its end. */
const END = 40;

/** Which days carry a date under the chart: all of a few, else the ends and
 * one between. */
const FEW_DAYS = 6;
const labelled = (count) =>
  count <= FEW_DAYS
    ? [...Array(count).keys()]
    : [0, Math.floor((count - 1) / 2), count - 1];

const fromTop = (height) => `${(1 - height) * 100}%`;

/** The values of the axis, evenly from the top down, with a line at each. */
function Ticks({ ticks }) {
  return ticks.map((tick, index) => {
    const top = `${(index / (ticks.length - 1)) * 100}%`;
    return (
      // eslint-disable-next-line react/no-array-index-key
      <React.Fragment key={index}>
        <Box
          sx={{
            position: "absolute",
            left: 0,
            right: 0,
            top,
            borderTop: "1px solid",
            borderColor: "border.subtle",
          }}
        />
        <Typography
          variant="caption"
          sx={{
            position: "absolute",
            right: "100%",
            top,
            transform: "translateY(-50%)",
            pr: 1,
            color: "text.tertiary",
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {tick}
        </Typography>
      </React.Fragment>
    );
  });
}
Ticks.propTypes = { ticks: PropTypes.arrayOf(PropTypes.string).isRequired };

/** The bar of how many answers there were; hatched for a week the range holds
 * only in part, which is lower for that alone. */
function volumeSx(theme, isText, isCut) {
  const color = isText ? quietMarkColor(theme) : theme.palette.divider;
  if (!isCut) return { bgcolor: color };
  return {
    boxSizing: "border-box",
    border: `1px solid ${color}`,
    borderBottom: 0,
    backgroundImage: `repeating-linear-gradient(135deg, ${color} 0 2px, transparent 2px 5px)`,
  };
}

/** One day: a small faint dot, or a full one where the line goes through the
 * days themselves or chance does not explain the day. */
function Dot({ point, isFaint }) {
  const few = point.n < FEW_ANSWERS && !point.unusual;
  const size = point.unusual ? 9 : isFaint ? 5 : 7;
  return (
    <Box
      sx={{
        position: "absolute",
        top: 0,
        left: "50%",
        bottom: VOLUME + GAP,
      }}
    >
      <Box
        className="score-dot"
        data-testid={point.unusual ? "score-day-unusual" : undefined}
        sx={{
          position: "absolute",
          top: fromTop(point.height),
          width: size,
          height: size,
          ml: `${-size / 2}px`,
          mt: `${-size / 2}px`,
          borderRadius: "50%",
          boxSizing: "border-box",
          transition: "transform 100ms",
          ...(isFaint && !point.unusual
            ? { bgcolor: faintMarkColor }
            : {
                border: "1.5px solid",
                borderColor: markColor,
                bgcolor: few ? "background.paper" : markColor,
              }),
          // On top of the line, apart from it.
          ...(point.unusual && {
            boxShadow: (theme) => `0 0 0 2px ${theme.palette.background.paper}`,
          }),
        }}
      />
    </Box>
  );
}
Dot.propTypes = { point: PropTypes.object.isRequired, isFaint: PropTypes.bool };

export default function ScoreTrend({ report, linksOf }) {
  const theme = useTheme();
  const { distribution, trend_step: step, window } = report;
  const scale = report.details.scale;
  const model = trendModel({ ...report, scale });
  const { points, line } = model;
  const measure = measureName(distribution, report.details.headline.category);
  const say = (value) => measureValue(distribution, value, scale);
  const isText = distribution.kind === "text";
  const isFaint = line.over > 1;
  const volumes = barHeights(points.map((point) => point.n));
  const at = (index) => ((index + 0.5) / points.length) * 100;
  // The days themselves are joined across those without answers; a line of
  // several days together stops where none of them had any.
  const paths = line.heights
    .reduce(
      (parts, height, index) => {
        if (height == null) return isFaint ? [...parts, []] : parts;
        parts[parts.length - 1].push(`${at(index)},${(1 - height) * 100}`);
        return parts;
      },
      [[]],
    )
    .filter((part) => part.length);
  const right = line.end ? `${END}px` : 0;
  // The values of the axis are round ones, not averages.
  const ticks = [model.max, (model.max + model.min) / 2, model.min].map(
    (value) =>
      distribution.kind === "numeric"
        ? number(value, distribution.label.type, scale)
        : say(value),
  );
  const dates = labelled(points.length);
  const dayForm = isSameYear(new Date(window.start), new Date(window.end))
    ? "d MMM"
    : "d MMM yyyy";
  const dayText = (point) => {
    const from = new Date(point.start);
    if (step === "day") return format(from, dayForm);
    return `${format(from, "d MMM")} to ${format(
      new Date(new Date(point.end) - 1),
      dayForm,
    )}`;
  };
  const wordsOf = (point) => {
    const answers = plural(point.n, "answer");
    if (isText || !point.n) return `${dayText(point)}: ${answers}`;
    return `${dayText(point)}: ${say(point.value)} ${
      distribution.kind === "categorical" ? measure.toLowerCase() : "on average"
    }, ${answers}${point.unusual ? ". Further off than chance explains" : ""}`;
  };
  const linksOfDay = (point) =>
    linksOf(point.items, { from: point.start, to: point.end });

  // What the marks mean, only for the ones that are there.
  const unusual = points.filter((point) => point.unusual).length;
  const one = step === "week" ? "week" : "day";
  const cut = points.filter((point) => point.days && point.n);
  const hatched =
    cut.length > 0 &&
    `Hatched: only part of the week is in the range, ${list(
      cut.map(
        (point) =>
          `${plural(point.days, "day")} from ${format(
            new Date(point.start),
            "d MMM",
          )}`,
      ),
    )}.`;
  const key = isText
    ? [hatched].filter(Boolean)
    : [
        isFaint &&
          `Line: the ${line.over} days up to each day${
            line.end ? `, ${say(line.end.value)} at its end` : ""
          }. Dots: single days,`,
        isFaint &&
          (unusual
            ? "large where chance does not explain the day."
            : "none further off than chance explains."),
        !isFaint &&
          unusual > 0 &&
          `Large: a ${one} further off than chance explains.`,
        model.before &&
          `Dashed: ${say(model.before.value)} in ${beforeText(
            report.details.before_window,
          )}.`,
        !isFaint &&
          points.some(
            (point) => point.n && point.n < FEW_ANSWERS && !point.unusual,
          ) &&
          `Hollow: fewer than ${FEW_ANSWERS} answers.`,
        "Grey bars: how many answers.",
        hatched,
      ].filter(Boolean);

  const stops = useOneTabStop();
  // A finger is wider than a day: it picks the day under it, and the line
  // below the chart holds the link.
  const [touched, setTouched] = useState(null);
  const byTouch = useRef(false);
  const pick = (event) => {
    byTouch.current = event.pointerType === "touch";
    if (!byTouch.current) return;
    const box = event.currentTarget.getBoundingClientRect();
    const share = (event.clientX - box.left) / box.width;
    setTouched(
      Math.min(
        points.length - 1,
        Math.max(0, Math.floor(share * points.length)),
      ),
    );
  };
  const picked = touched == null ? null : points[touched];

  return (
    <Box
      sx={{ flex: 1, display: "flex", flexDirection: "column", minHeight: 0 }}
    >
      <Box
        role="group"
        aria-label={`${measure}, ${step} by ${step}. Arrow keys move between ${step}s`}
        {...stops.group}
        sx={{
          position: "relative",
          ml: `${AXIS}px`,
          mr: right,
          // The highest dot and its label stay inside the part.
          mt: 0.5,
          flex: 1,
          minHeight: PLOT.min + GAP + VOLUME,
          maxHeight: PLOT.max + GAP + VOLUME,
          display: "flex",
          flexDirection: "column",
        }}
      >
        {!isText && (
          <Box sx={{ position: "relative", flex: 1 }}>
            <Ticks ticks={ticks} />
            {model.before && (
              <Box
                sx={{
                  position: "absolute",
                  left: 0,
                  right: 0,
                  top: fromTop(model.before.height),
                  borderTop: "1px dashed",
                  borderColor: "text.disabled",
                }}
              />
            )}
            <Box
              component="svg"
              aria-hidden
              viewBox="0 0 100 100"
              preserveAspectRatio="none"
              sx={{
                position: "absolute",
                inset: 0,
                width: 1,
                height: 1,
                overflow: "visible",
              }}
            >
              {paths.map((part) => (
                <polyline
                  key={part[0]}
                  points={part.join(" ")}
                  fill="none"
                  stroke={markColor(theme)}
                  strokeWidth={2}
                  strokeLinejoin="round"
                  strokeLinecap="round"
                  vectorEffect="non-scaling-stroke"
                />
              ))}
            </Box>
            {line.end && (
              <Typography
                aria-hidden
                data-testid="score-line-end"
                sx={{
                  ...text12,
                  ...NUM,
                  position: "absolute",
                  left: "100%",
                  top: fromTop(line.end.height),
                  transform: "translateY(-50%)",
                  pl: 0.5,
                  fontWeight: 600,
                  whiteSpace: "nowrap",
                }}
              >
                {say(line.end.value)}
              </Typography>
            )}
          </Box>
        )}
        <Box
          sx={{
            ...(isText ? { flex: 1 } : { height: VOLUME, mt: `${GAP}px` }),
            position: "relative",
            display: "flex",
            alignItems: "flex-end",
          }}
        >
          {isText && <Ticks ticks={[model.max.toLocaleString(), "0"]} />}
          {volumes.map((height, index) => (
            <Box
              key={points[index].date}
              sx={{
                flex: 1,
                height: `${height}%`,
                px: { xs: "0.5px", sm: "1px" },
              }}
            >
              <Box
                sx={{
                  height: 1,
                  mx: "auto",
                  maxWidth: 24,
                  borderRadius: "2px 2px 0 0",
                  ...volumeSx(theme, isText, Boolean(points[index].days)),
                }}
              />
            </Box>
          ))}
        </Box>
        <Box
          onPointerDown={pick}
          onPointerMove={pick}
          onClickCapture={(event) => {
            if (!byTouch.current) return;
            event.preventDefault();
            event.stopPropagation();
          }}
          sx={{
            position: "absolute",
            inset: 0,
            display: "flex",
            touchAction: "pan-y",
          }}
        >
          {points.map((point, index) => {
            const words = wordsOf(point);
            const links = linksOfDay(point);
            return (
              <OpensItems
                key={point.date}
                links={links}
                label={words}
                title={
                  <>
                    {words}
                    <br />
                    Opens {links.map((link) => link.text).join(", ")}
                  </>
                }
                data-testid="score-day"
                {...stops.item(index, links.length > 0)}
                sx={{
                  position: "relative",
                  flex: 1,
                  minWidth: 0,
                  p: 0,
                  "&:hover .score-dot": { transform: "scale(1.5)" },
                  ...(touched === index && { bgcolor: "action.selected" }),
                }}
              >
                {!isText && point.height != null && (
                  <Dot point={point} isFaint={isFaint} />
                )}
              </OpensItems>
            );
          })}
        </Box>
      </Box>
      <Box
        sx={{
          position: "relative",
          height: 16,
          mt: 0.5,
          ml: `${AXIS}px`,
          mr: right,
        }}
      >
        {dates.map((index, position) => (
          <Typography
            key={points[index].date}
            variant="caption"
            sx={{
              position: "absolute",
              left: `${at(index)}%`,
              transform:
                points.length <= 12 ||
                (position > 0 && position < dates.length - 1)
                  ? "translateX(-50%)"
                  : position === 0
                    ? "translateX(-8px)"
                    : "translateX(calc(-100% + 8px))",
              color: "text.tertiary",
              whiteSpace: "nowrap",
            }}
          >
            {format(new Date(points[index].start), dayForm)}
          </Typography>
        ))}
      </Box>
      {picked && (
        <Typography
          role="status"
          sx={{ fontSize: 12, lineHeight: "18px", mt: 1, ml: `${AXIS}px` }}
        >
          {wordsOf(picked)}.{" "}
          {linksOfDay(picked).length > 0 && (
            <>
              Open <ItemsInText links={linksOfDay(picked)} />.
            </>
          )}
        </Typography>
      )}
      {key.length > 0 && (
        <Typography
          variant="caption"
          component="p"
          sx={{ color: "text.tertiary", mt: 0.5, ml: `${AXIS}px` }}
        >
          {key.join(" ")}
        </Typography>
      )}
    </Box>
  );
}
ScoreTrend.propTypes = {
  report: PropTypes.object.isRequired,
  linksOf: PropTypes.func.isRequired,
};
