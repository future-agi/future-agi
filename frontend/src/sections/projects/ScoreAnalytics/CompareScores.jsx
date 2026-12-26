import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Link,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { Link as RouterLink } from "react-router-dom";
import CustomTooltip from "src/components/tooltip";
import { markColor } from "./scoreColors";
import { itemHref } from "./scoreLinks";
import { FOCUS_SX, Hint, TEXT_LINK_SX } from "./scoreParts";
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

function Points({ projectId, points, xName, yName, at }) {
  const range = (key) => {
    const values = points.map((point) => point[key]);
    const min = Math.min(...values);
    const max = Math.max(...values);
    return min === max ? [min - 1, max + 1] : [min, max];
  };
  const [x0, x1] = range("x");
  const [y0, y1] = range("y");
  const scaleOf = (min, max) => ({ min, max });
  return (
    <Box sx={{ maxWidth: 640 }}>
      <Typography variant="caption" sx={{ color: "text.tertiary" }}>
        {yName}, {number(y0, null, scaleOf(y0, y1))} to{" "}
        {number(y1, null, scaleOf(y0, y1))}
      </Typography>
      <Box
        role="group"
        aria-label={`${xName} against ${yName}`}
        sx={{
          position: "relative",
          height: PLOT,
          my: 0.5,
          borderLeft: "1px solid",
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        {points.map((point) => {
          const href = itemHref(projectId, refOf(point), at);
          const words = `${xName} ${number(
            point.x,
            null,
            scaleOf(x0, x1),
          )}, ${yName} ${number(point.y, null, scaleOf(y0, y1))}`;
          const id = point.trace_id || point.span_id;
          return (
            <CustomTooltip key={id} title={words}>
              <Box
                component={href ? RouterLink : "span"}
                {...(href && { to: href })}
                aria-label={href ? `${words}. Open the trace` : words}
                role={href ? undefined : "img"}
                sx={{
                  position: "absolute",
                  // Twelve pixels to hit, seven to see.
                  width: 12,
                  height: 12,
                  ml: "-6px",
                  mb: "-6px",
                  left: `${4 + ((point.x - x0) / (x1 - x0)) * 92}%`,
                  bottom: `${4 + ((point.y - y0) / (y1 - y0)) * 92}%`,
                  borderRadius: "50%",
                  "&::after": {
                    content: '""',
                    position: "absolute",
                    inset: "2.5px",
                    borderRadius: "50%",
                    bgcolor: markColor,
                    opacity: 0.6,
                  },
                  "&:hover::after": { opacity: 1, inset: "1px" },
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
        sx={{ color: "text.tertiary", textAlign: "right" }}
      >
        {xName}, {number(x0, null, scaleOf(x0, x1))} to{" "}
        {number(x1, null, scaleOf(x0, x1))}
      </Typography>
    </Box>
  );
}
Points.propTypes = {
  projectId: PropTypes.string,
  points: PropTypes.array.isRequired,
  xName: PropTypes.string.isRequired,
  yName: PropTypes.string.isRequired,
  at: PropTypes.string,
};

function Cells({ projectId, label, agreement, at }) {
  const theme = useTheme();
  const { labels, matrix, pairs } = agreement;
  const { rows, columns } = crossedAnswers(agreement);
  const type = label.type;
  const top = Math.max(...matrix.flat(), 1);
  const [picked, setPicked] = useState(null);
  const listed = picked
    ? (pairs ?? []).filter((pair) => pair.a === picked.a && pair.b === picked.b)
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
                          outlineColor: "primary.main",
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
            {label.name} {valueName(type, picked.a)}, {agreement.label.name}{" "}
            {valueName(type, picked.b)}:{" "}
            {listed.map((pair, index) => {
              const ref = refOf(pair);
              const href = itemHref(projectId, ref, at);
              const id = pair.trace_id || pair.span_id;
              return (
                <React.Fragment key={id}>
                  {index > 0 && ", "}
                  {href ? (
                    <Link component={RouterLink} to={href} sx={TEXT_LINK_SX}>
                      {id.slice(0, 8)}
                    </Link>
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
  at: PropTypes.string,
};

export default function CompareScores({ projectId, label, agreement, at }) {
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
  if (!agreement)
    return say(
      "Pick a second score to see whether the two say the same about the traces that have both.",
    );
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
          xName={label.name}
          yName={other.name}
          at={at}
        />
      ) : (
        <Cells
          projectId={projectId}
          label={label}
          agreement={agreement}
          at={at}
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
  agreement: PropTypes.object,
  at: PropTypes.string,
};
