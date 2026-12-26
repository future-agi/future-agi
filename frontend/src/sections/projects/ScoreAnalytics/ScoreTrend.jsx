import React from "react";
import PropTypes from "prop-types";
import { Box, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { format } from "date-fns";
import { FEW_ANSWERS, barHeights, trendModel } from "./scoreBars";
import { markColor } from "./scoreColors";
import { OpensItems } from "./scoreParts";
import { beforeText, measureName, measureValue, plural } from "./scoreText";

// The headline day by day (or week by week), with how many answers each day
// had under it, and the period before as a dashed line. Each day is a link as
// tall as the chart, to what was scored that day. The chart is as tall as its
// place, within reason.

const PLOT = { min: 116, max: 220 };
const VOLUME = 26;
const GAP = 8;
const AXIS = 44;

const dayText = (point, step) => {
  const from = new Date(point.start);
  if (step === "day") return format(from, "d MMM");
  return `${format(from, "d MMM")} to ${format(
    new Date(new Date(point.end) - 1),
    "d MMM",
  )}`;
};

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

export default function ScoreTrend({ report, linksOf }) {
  const theme = useTheme();
  const { distribution, trend_step: step } = report;
  const scale = report.details.scale;
  const model = trendModel({ ...report, scale });
  const { points } = model;
  const measure = measureName(distribution, report.details.headline.category);
  const say = (value) => measureValue(distribution, value, scale);
  const isText = distribution.kind === "text";
  const volumes = barHeights(points.map((point) => point.n));
  const at = (index) => ((index + 0.5) / points.length) * 100;
  const line = points
    .map((point, index) =>
      point.height == null ? null : `${at(index)},${(1 - point.height) * 100}`,
    )
    .filter(Boolean)
    .join(" ");
  const ticks = [model.max, (model.max + model.min) / 2, model.min].map(say);
  const dates = labelled(points.length);
  // What the marks mean, only for the ones that are there.
  const key = isText
    ? []
    : [
        model.before &&
          `Dashed: ${say(model.before.value)} in ${beforeText(
            report.details.before_window,
          )}.`,
        points.some((point) => point.n && point.n < FEW_ANSWERS) &&
          `Hollow: fewer than ${FEW_ANSWERS} answers.`,
        "Grey bars: how many answers.",
      ].filter(Boolean);

  return (
    <Box
      sx={{ flex: 1, display: "flex", flexDirection: "column", minHeight: 0 }}
    >
      <Box
        role="group"
        aria-label={`${measure}, ${step} by ${step}`}
        sx={{
          position: "relative",
          ml: `${AXIS}px`,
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
              <polyline
                points={line}
                fill="none"
                stroke={markColor(theme)}
                strokeWidth={2}
                strokeLinejoin="round"
                vectorEffect="non-scaling-stroke"
              />
            </Box>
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
                  bgcolor: isText ? markColor : "divider",
                }}
              />
            </Box>
          ))}
        </Box>
        <Box sx={{ position: "absolute", inset: 0, display: "flex" }}>
          {points.map((point) => {
            const few = point.n < FEW_ANSWERS;
            const when = dayText(point, step);
            const answers = plural(point.n, "answer");
            const words = isText
              ? `${when}: ${answers}`
              : `${when}: ${say(point.value)} ${
                  distribution.kind === "categorical"
                    ? measure.toLowerCase()
                    : "on average"
                }, ${answers}`;
            const links = linksOf(point.items, {
              from: point.start,
              to: point.end,
            });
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
                sx={{
                  position: "relative",
                  flex: 1,
                  minWidth: 0,
                  p: 0,
                  "&:hover .score-dot": { transform: "scale(1.5)" },
                }}
              >
                {!isText && point.height != null && (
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
                      sx={{
                        position: "absolute",
                        top: fromTop(point.height),
                        width: { xs: 5, sm: 7 },
                        height: { xs: 5, sm: 7 },
                        ml: { xs: "-2.5px", sm: "-3.5px" },
                        mt: { xs: "-2.5px", sm: "-3.5px" },
                        borderRadius: "50%",
                        border: "1.5px solid",
                        borderColor: markColor,
                        bgcolor: few ? "background.paper" : markColor,
                        transition: "transform 100ms",
                      }}
                    />
                  </Box>
                )}
              </OpensItems>
            );
          })}
        </Box>
      </Box>
      <Box sx={{ position: "relative", height: 16, mt: 0.5, ml: `${AXIS}px` }}>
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
            {format(new Date(points[index].start), "d MMM")}
          </Typography>
        ))}
      </Box>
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
