import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  MenuItem,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import CustomTooltip from "src/components/tooltip";
import { markColor } from "./scoreColors";
import { itemHref } from "./scoreLinks";
import {
  FOCUS_SX,
  Hint,
  ItemLink,
  TEXT_LINK_SX,
  useOneTabStop,
} from "./scoreParts";
import {
  compareText,
  crossedAnswers,
  number,
  plural,
  valueName,
} from "./scoreText";

// Two scores of the same traces and spans set against each other: a sentence,
// then one drawing. Two numbers are points, each a link to its trace; two sets
// of answers are a table whose cells list the traces in them.

const text12 = { fontSize: 12, lineHeight: "18px" };
const PLOT = 240;

const refOf = (entry) => ({
  source_type: entry.span_id ? "observation_span" : "trace",
  trace_id: entry.trace_id,
  span_id: entry.span_id,
});

/** The points by where they are drawn: several traces with the same two
 * answers are one dot, which opens them one after the other. */
const dotsOf = (points) => {
  const dots = new Map();
  points.forEach((point) => {
    const key = `${point.x}|${point.y}`;
    if (!dots.has(key)) dots.set(key, { x: point.x, y: point.y, points: [] });
    dots.get(key).points.push(point);
  });
  // In reading order, for the arrow keys.
  return [...dots.values()].sort((a, b) => a.x - b.x || a.y - b.y);
};

const DOT = { hit: 14, one: 7, most: 13 };
const AXIS = 36;

/** The numbers along an axis: every star, else its ends and the middle. */
const ticksOf = (min, max, type) =>
  type === "star" && Number.isInteger(min) && max - min <= 10
    ? [...Array(Math.floor(max - min) + 1).keys()].map((step) => min + step)
    : [min, (min + max) / 2, max];

function Points({ projectId, points, x, y, itemsFrom }) {
  const stops = useOneTabStop();
  // The scale of the score, where it has one, so that answers between 0 and
  // 0.6 of 1 look like that; wider where an answer lies outside it.
  const range = (key, scale) => {
    const values = points.map((point) => point[key]);
    const min = Math.min(scale?.min ?? Infinity, ...values);
    const max = Math.max(scale?.max ?? -Infinity, ...values);
    return min === max ? [min - 1, max + 1] : [min, max];
  };
  const [x0, x1] = range("x", x.scale);
  const [y0, y1] = range("y", y.scale);
  const scaleOf = (min, max) => ({ min, max });
  // Inside the frame, with room for a dot at either end.
  const placeOf = (value, min, max) =>
    `${4 + ((value - min) / (max - min)) * 92}%`;
  const dots = dotsOf(points);
  const tick = {
    variant: "caption",
    "aria-hidden": true,
    "data-testid": "score-tick",
  };
  const tickSx = {
    position: "absolute",
    color: "text.tertiary",
    fontVariantNumeric: "tabular-nums",
  };
  return (
    <Box sx={{ maxWidth: 640 }}>
      <Typography variant="caption" sx={{ color: "text.tertiary" }}>
        {y.name}
      </Typography>
      <Box
        role="group"
        aria-label={`${x.name} against ${y.name}. Arrow keys move between the dots`}
        {...stops.group}
        sx={{
          position: "relative",
          height: PLOT,
          mt: 0.5,
          ml: `${AXIS}px`,
          borderLeft: "1px solid",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {ticksOf(y0, y1, y.type).map((value) => (
          <Typography
            key={`y${value}`}
            {...tick}
            sx={{
              ...tickSx,
              right: "100%",
              bottom: placeOf(value, y0, y1),
              transform: "translateY(50%)",
              pr: 0.75,
            }}
          >
            {number(value, null, scaleOf(y0, y1))}
          </Typography>
        ))}
        {ticksOf(x0, x1, x.type).map((value) => (
          <Typography
            key={`x${value}`}
            {...tick}
            sx={{
              ...tickSx,
              top: "100%",
              left: placeOf(value, x0, x1),
              transform: "translateX(-50%)",
              pt: 0.25,
            }}
          >
            {number(value, null, scaleOf(x0, x1))}
          </Typography>
        ))}
        {dots.map((dot, index) => {
          const count = dot.points.length;
          const said = `${x.name} ${number(
            dot.x,
            null,
            scaleOf(x0, x1),
          )}, ${y.name} ${number(dot.y, null, scaleOf(y0, y1))}`;
          const words =
            count > 1 ? `${said}: ${count.toLocaleString()} of them` : said;
          const entries = dot.points.map((point) => ({
            item: refOf(point),
            said,
          }));
          const href = itemHref(projectId, entries[0].item, itemsFrom);
          // The area grows with how many there are, up to what still fits.
          const size = Math.min(DOT.most, DOT.one * Math.sqrt(count));
          return (
            <CustomTooltip key={`${dot.x}|${dot.y}`} show title={words}>
              <Box
                component={href ? ItemLink : "span"}
                {...(href && { entries, index: 0, href })}
                {...stops.item(index, Boolean(href))}
                data-testid="score-dot"
                aria-label={href ? `${words}. Open` : words}
                role={href ? undefined : "img"}
                sx={{
                  position: "absolute",
                  width: DOT.hit,
                  height: DOT.hit,
                  ml: `${-DOT.hit / 2}px`,
                  mb: `${-DOT.hit / 2}px`,
                  left: placeOf(dot.x, x0, x1),
                  bottom: placeOf(dot.y, y0, y1),
                  borderRadius: "50%",
                  "&::after": {
                    content: '""',
                    position: "absolute",
                    inset: `${(DOT.hit - size) / 2}px`,
                    borderRadius: "50%",
                    bgcolor: markColor,
                    opacity: 0.65,
                  },
                  "&:hover::after": { opacity: 1 },
                  ...FOCUS_SX,
                }}
              />
            </CustomTooltip>
          );
        })}
      </Box>
      <Typography
        variant="caption"
        component="p"
        // Below the numbers of the axis.
        sx={{ color: "text.tertiary", textAlign: "right", pt: 2.25 }}
      >
        {x.name}
      </Typography>
    </Box>
  );
}
const axisShape = PropTypes.shape({
  name: PropTypes.string.isRequired,
  type: PropTypes.string,
  scale: PropTypes.object,
});
Points.propTypes = {
  projectId: PropTypes.string,
  points: PropTypes.array.isRequired,
  x: axisShape.isRequired,
  y: axisShape.isRequired,
  itemsFrom: PropTypes.string,
};

function Cells({ projectId, label, agreement, itemsFrom }) {
  const theme = useTheme();
  const { labels, matrix, pairs } = agreement;
  const { rows, columns } = crossedAnswers(agreement);
  const type = label.type;
  const top = Math.max(...matrix.flat(), 1);
  const [picked, setPicked] = useState(null);
  const said =
    picked &&
    `${label.name} ${valueName(type, picked.a)}, ${agreement.label.name} ${valueName(type, picked.b)}`;
  const entries = picked
    ? (pairs ?? [])
        .filter((pair) => pair.a === picked.a && pair.b === picked.b)
        .map((pair) => ({ item: refOf(pair), said }))
    : [];
  return (
    <>
      <Box sx={{ overflowX: "auto" }}>
        <Table
          size="small"
          aria-label={`${label.name} against ${agreement.label.name}`}
          sx={{ width: "auto", "& td, & th": { ...text12, border: 0 } }}
        >
          <TableHead>
            <TableRow>
              <TableCell sx={{ color: "text.tertiary" }}>
                {label.name} ↓ {agreement.label.name} →
              </TableCell>
              {columns.map((value) => (
                <TableCell key={value} align="center">
                  {valueName(type, value)}
                </TableCell>
              ))}
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((a) => (
              <TableRow key={a}>
                <TableCell component="th" scope="row">
                  {valueName(type, a)}
                </TableCell>
                {columns.map((b) => {
                  const count = matrix[labels.indexOf(a)][labels.indexOf(b)];
                  const isPicked = picked?.a === a && picked?.b === b;
                  return (
                    <TableCell key={b} align="center" sx={{ p: "1px" }}>
                      <Box
                        component={count ? "button" : "span"}
                        {...(count && {
                          type: "button",
                          "aria-pressed": isPicked,
                          "aria-label": `${label.name} ${valueName(
                            type,
                            a,
                          )} and ${agreement.label.name} ${valueName(
                            type,
                            b,
                          )}: ${count}. List them`,
                          onClick: () => setPicked(isPicked ? null : { a, b }),
                        })}
                        sx={{
                          ...text12,
                          fontFamily: "inherit",
                          fontVariantNumeric: "tabular-nums",
                          display: "block",
                          width: 1,
                          minWidth: 64,
                          py: 0.75,
                          m: 0,
                          border: 0,
                          borderRadius: "4px",
                          color: count ? "text.primary" : "text.tertiary",
                          cursor: count ? "pointer" : "default",
                          bgcolor: alpha(
                            markColor(theme),
                            count ? 0.06 + (count / top) * 0.34 : 0,
                          ),
                          outline: isPicked ? "2px solid" : "none",
                          outlineColor: markColor,
                          outlineOffset: -2,
                          ...(count && FOCUS_SX),
                        }}
                      >
                        {count.toLocaleString()}
                      </Box>
                    </TableCell>
                  );
                })}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </Box>
      <Typography
        component="div"
        sx={{ ...text12, color: "text.secondary", mt: 1 }}
      >
        {!picked && "Pick a number to list what is behind it."}
        {picked && (
          <>
            {said}:{" "}
            {entries.map(({ item }, index) => {
              const href = itemHref(projectId, item, itemsFrom);
              // Several spans can be of one trace.
              const id = item.span_id || item.trace_id;
              return (
                <React.Fragment key={id}>
                  {index > 0 && ", "}
                  {href ? (
                    <ItemLink
                      entries={entries}
                      index={index}
                      href={href}
                      sx={TEXT_LINK_SX}
                    >
                      {id.slice(0, 8)}
                    </ItemLink>
                  ) : (
                    id.slice(0, 8)
                  )}
                </React.Fragment>
              );
            })}
            {agreement.points_truncated &&
              " (only some of them are listed here)"}
          </>
        )}
      </Typography>
    </>
  );
}
Cells.propTypes = {
  projectId: PropTypes.string,
  label: PropTypes.object.isRequired,
  agreement: PropTypes.object.isRequired,
  itemsFrom: PropTypes.string,
};

/** Which other score this one is set against, if any. */
export function CompareWith({ others, picked, onPick }) {
  const words = picked
    ? `Compared with ${picked.name}`
    : "Compare with another score";
  return (
    <TextField
      select
      size="small"
      value={picked?.id ?? ""}
      onChange={(event) => onPick(event.target.value)}
      SelectProps={{
        displayEmpty: true,
        renderValue: () => (picked ? picked.name : words),
        SelectDisplayProps: { "aria-label": words },
      }}
      sx={{ minWidth: 200 }}
    >
      {picked && <MenuItem value="">No comparison</MenuItem>}
      {others.map((item) => (
        <MenuItem key={item.id} value={item.id}>
          {item.name}
          {item.n != null && (
            <Box component="span" sx={{ color: "text.tertiary", ml: 0.75 }}>
              {item.n.toLocaleString()} in common
            </Box>
          )}
        </MenuItem>
      ))}
    </TextField>
  );
}
CompareWith.propTypes = {
  others: PropTypes.array.isRequired,
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
};

export default function CompareScores({
  projectId,
  label,
  scale,
  agreement,
  itemsFrom,
}) {
  const say = (text) => (
    <Typography
      sx={{
        ...text12,
        color: "text.secondary",
        maxWidth: "76ch",
        textWrap: "pretty",
      }}
    >
      {text}
    </Typography>
  );
  // Picked just now, and not read yet.
  if (!agreement) return null;
  const other = agreement.label;
  if (agreement.status === "incompatible")
    return say(
      `${label.name} and ${other.name} can't be compared: compare two numbers, or two scores with the same kind of answers.`,
    );
  if (agreement.status === "insufficient_overlap")
    return say(
      agreement.n
        ? `Only ${plural(agreement.n, "trace or span has", "traces or spans have")} both scores. It takes at least ${agreement.min_overlap} to compare them.`
        : `Nothing has both ${label.name} and ${other.name}.`,
    );
  const { text, hint } = compareText(agreement, label.name);
  const numeric = agreement.kind === "numeric";
  return (
    <>
      <Box sx={{ mb: 1.5 }}>{say(<Hint title={hint}>{text}</Hint>)}</Box>
      {numeric ? (
        <Points
          projectId={projectId}
          points={agreement.points}
          x={{ name: label.name, type: label.type, scale }}
          y={{ name: other.name, type: other.type, scale: agreement.scale }}
          itemsFrom={itemsFrom}
        />
      ) : (
        <Cells
          projectId={projectId}
          label={label}
          agreement={agreement}
          itemsFrom={itemsFrom}
        />
      )}
      {numeric && agreement.points_truncated && (
        <Typography variant="caption" sx={{ color: "text.tertiary" }}>
          The chart shows {agreement.points.length.toLocaleString()} of{" "}
          {agreement.n.toLocaleString()}; the sentence is about all of them.
        </Typography>
      )}
    </>
  );
}
CompareScores.propTypes = {
  projectId: PropTypes.string,
  label: PropTypes.object.isRequired,
  scale: PropTypes.object,
  agreement: PropTypes.object,
  itemsFrom: PropTypes.string,
};
