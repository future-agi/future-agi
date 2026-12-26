import React from "react";
import PropTypes from "prop-types";
import { Box, Link, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import ContentSkeleton from "src/components/content-skeleton";
import CustomTooltip from "src/components/tooltip";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { dsRadius } from "src/theme/ds-tokens";
import { TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import {
  FOCUS_SX,
  MiniSpread,
  ScoreTypeIcon,
  TEXT_LINK_SX,
} from "./scoreParts";
import {
  SOURCE_LABELS,
  agoText,
  beforeText,
  changeCell,
  giversText,
  headline,
  itemsText,
  list,
  plural,
} from "./scoreText";

// Every score of the project, a row each: what it says, how the answers
// spread, what changed, who gave it. A row opens its score, so to a screen
// reader this is a list of links and each says its row. The columns follow the
// width of the table, not of the window: beside an open menu a small laptop
// leaves too little for all of them, and the last answer then stands under who
// gave it; narrower still, each row stacks.

const COMPACT = "@container scores (min-width: 660px)";
const FULL = "@container scores (min-width: 940px)";
const COLUMNS = {
  compact:
    "minmax(110px, 1.1fr) minmax(130px, 1.2fr) 96px 112px 56px minmax(96px, 0.9fr)",
  full: "minmax(130px, 1.1fr) minmax(170px, 1.3fr) 120px 128px 64px minmax(110px, 1fr) 76px",
};
const TONES = {
  good: { color: "status.success.fg", fontWeight: 500 },
  bad: { color: "status.danger.fg", fontWeight: 500 },
  known: { color: "text.primary", fontWeight: 500 },
  quiet: { color: "text.tertiary" },
};
const ROW_SX = {
  display: "grid",
  alignItems: "center",
  gridTemplateColumns: "minmax(0, 1fr) auto",
  columnGap: 1.5,
  rowGap: 0.25,
  px: 1.5,
  [COMPACT]: {
    gridTemplateColumns: COLUMNS.compact,
    rowGap: 0,
    columnGap: 1.5,
  },
  [FULL]: { gridTemplateColumns: COLUMNS.full, columnGap: 2, px: 2 },
};
/** A cell: its place where the row stacks, and none where there are columns. */
const cell = (gridColumn, gridRow, sx, columns) => ({
  minWidth: 0,
  gridColumn,
  gridRow,
  ...sx,
  [COMPACT]: { gridColumn: "auto", gridRow: "auto", ...columns },
});
const ONLY_FULL = { display: "none", [FULL]: { display: "block" } };
const NOT_FULL = { [FULL]: { display: "none" } };
const NOT_STACKED = { display: "none", [COMPACT]: { display: "block" } };
const ONLY_STACKED = { [COMPACT]: { display: "none" } };

const text12 = { fontSize: 12, lineHeight: "18px" };

function HeadCell({ children, sx }) {
  return (
    <Typography variant="caption" sx={{ color: "text.tertiary", ...sx }}>
      {children}
    </Typography>
  );
}
HeadCell.propTypes = { children: PropTypes.node, sx: PropTypes.object };

function Says({ row }) {
  const { figure, rest, quote } = headline(row);
  if (row.kind === "text")
    return (
      <OverflowTooltip title={quote || ""}>
        <Typography noWrap sx={{ ...text12, color: "text.secondary" }}>
          {quote ? `“${quote}”` : "—"}
        </Typography>
      </OverflowTooltip>
    );
  return (
    <OverflowTooltip title={`${figure} ${rest}`}>
      <Typography noWrap sx={{ ...text12, color: "text.secondary" }}>
        <Typography
          component="span"
          variant="title_sm"
          sx={{ color: "text.primary", fontVariantNumeric: "tabular-nums" }}
        >
          {figure}
        </Typography>{" "}
        {rest}
      </Typography>
    </OverflowTooltip>
  );
}
Says.propTypes = { row: PropTypes.object.isRequired };

function ScoreRow({ row, href, comparison, now }) {
  const change = changeCell(row, comparison);
  const givers = giversText(row);
  const isText = row.kind === "text";
  const { figure, rest, quote } = headline(row);
  const last = agoText(row.last_at, now);
  return (
    <Box
      component={RouterLink}
      to={href}
      aria-label={[
        `${row.label.name}: ${isText ? quote || "written answers" : `${figure} ${rest}`}`,
        plural(row.n, "answer"),
        [change.text, change.from].filter(Boolean).join(" "),
        `given by ${givers.join(", ")}`,
        `last ${last}`,
      ].join(". ")}
      data-testid="score-row"
      sx={{
        ...ROW_SX,
        py: 1.25,
        color: "inherit",
        textDecoration: "none",
        "&:hover": { bgcolor: "action.hover" },
        ...FOCUS_SX,
        [COMPACT]: { ...ROW_SX[COMPACT], minHeight: 44, py: 0.5 },
      }}
    >
      <Box sx={cell(1, 1, { display: "flex", alignItems: "center", gap: 1 })}>
        <ScoreTypeIcon type={row.label.type} />
        <OverflowTooltip title={row.label.name}>
          <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
            {row.label.name}
          </Typography>
        </OverflowTooltip>
      </Box>
      <Box
        sx={cell("1 / 3", 2, {}, isText ? { gridColumn: "2 / 4" } : undefined)}
      >
        <Says row={row} />
      </Box>
      {!isText && (
        <Box sx={cell("1 / 3", 3, { my: 0.5 }, { my: 0 })}>
          <MiniSpread row={row} />
        </Box>
      )}
      <Box sx={cell(1, 4)}>
        <CustomTooltip show describeChild title={change.hint}>
          <Typography
            component="span"
            sx={{ ...text12, ...TONES[change.tone] }}
          >
            {change.text}
            {change.from && (
              // A finger has no hover to read the reason from.
              <Box
                component="span"
                sx={{
                  ...ONLY_STACKED,
                  color: "text.tertiary",
                  fontWeight: 400,
                }}
              >
                {" "}
                {change.from}
              </Box>
            )}
          </Typography>
        </CustomTooltip>
      </Box>
      <Typography
        sx={cell(
          2,
          1,
          {
            ...text12,
            textAlign: "right",
            fontVariantNumeric: "tabular-nums",
          },
          // Apart from the names that start right after the numbers.
          { pr: 1 },
        )}
      >
        {row.n.toLocaleString()}
        <Box
          component="span"
          sx={{ ...ONLY_STACKED, color: "text.tertiary" }}
        >
          {row.n === 1 ? " answer" : " answers"}
        </Box>
      </Typography>
      <Box sx={{ minWidth: 0, ...NOT_STACKED }}>
        <CustomTooltip
          show
          describeChild
          title={list(
            row.sources.map(
              (entry) =>
                `${SOURCE_LABELS[entry.score_source] ?? entry.score_source} ${entry.n.toLocaleString()}`,
            ),
          )}
        >
          <Typography
            noWrap
            component="span"
            sx={{ ...text12, display: "block", color: "text.secondary" }}
          >
            {givers.join(", ")}
          </Typography>
        </CustomTooltip>
        <Typography
          noWrap
          component="span"
          sx={{
            ...text12,
            display: "block",
            color: "text.tertiary",
            ...NOT_FULL,
          }}
        >
          {last}
        </Typography>
      </Box>
      <Typography
        noWrap
        sx={{
          ...text12,
          color: "text.tertiary",
          textAlign: "right",
          gridColumn: 2,
          gridRow: 4,
          [COMPACT]: { display: "none" },
          [FULL]: {
            display: "block",
            textAlign: "left",
            gridColumn: "auto",
            gridRow: "auto",
          },
        }}
      >
        {last}
      </Typography>
    </Box>
  );
}
ScoreRow.propTypes = {
  row: PropTypes.object.isRequired,
  href: PropTypes.string.isRequired,
  comparison: PropTypes.object.isRequired,
  now: PropTypes.number,
};

/** What this page is, and what it is not. */
export function OverviewTitle() {
  return (
    <>
      <Typography component="h1" variant="title_md">
        Annotation scores
      </Typography>
      <Typography
        component="p"
        sx={{
          fontSize: 13,
          lineHeight: "20px",
          mt: 0.5,
          maxWidth: "84ch",
          textWrap: "pretty",
          color: "text.secondary",
        }}
      >
        What people, end users and your own code say about the traces, spans and
        sessions of this project. Evals are not among them: they run by
        themselves and are shown with each trace.
      </Typography>
    </>
  );
}

/** What is on the page, in a sentence, and where the reviewers differ: the
 * traces worth going through. */
export function OverviewLead({ overview, scoreHref }) {
  const givers = giversText(overview, true);
  const differ = overview.scores
    .filter((row) => row.differ > 0)
    .sort((a, b) => b.differ - a.differ);
  const line = {
    ...text12,
    maxWidth: "110ch",
    textWrap: "pretty",
    color: "text.secondary",
  };
  return (
    <Box sx={{ mb: 1.5 }}>
      <Typography component="p" sx={line}>
        <Box component="span" sx={{ color: "text.primary", fontWeight: 600 }}>
          {plural(overview.scores.length, "score")},{" "}
          {plural(overview.n, "answer")}
        </Box>{" "}
        on {itemsText(overview.items)}, given by {list(givers)}.
      </Typography>
      {differ.length > 0 && (
        <Typography component="p" sx={line} data-testid="scores-differ">
          Reviewers gave different answers to the same trace or session:{" "}
          {differ.map((row, index) => (
            <React.Fragment key={row.label.id}>
              {index > 0 && ", "}
              <Link
                component={RouterLink}
                to={scoreHref(row.label.id)}
                sx={TEXT_LINK_SX}
              >
                {row.label.name} {row.differ.toLocaleString()}
              </Link>
            </React.Fragment>
          ))}
          .
        </Typography>
      )}
    </Box>
  );
}
OverviewLead.propTypes = {
  overview: PropTypes.object.isRequired,
  scoreHref: PropTypes.func.isRequired,
};

/** The frame of the table with its header; it is there before its rows. */
function Frame({ against, children }) {
  return (
    <Box
      sx={{
        containerType: "inline-size",
        containerName: "scores",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: `${dsRadius.lg}px`,
        overflow: "hidden",
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          ...ROW_SX,
          display: "none",
          minHeight: TABLE_HEADER_HEIGHT.default,
          borderBottom: "1px solid",
          borderColor: "divider",
          [COMPACT]: { ...ROW_SX[COMPACT], display: "grid" },
        }}
      >
        <HeadCell>Score</HeadCell>
        <HeadCell>Result</HeadCell>
        <HeadCell>Spread</HeadCell>
        <HeadCell>
          {against ? (
            <CustomTooltip show describeChild title={against}>
              <span>Change</span>
            </CustomTooltip>
          ) : (
            "Change"
          )}
        </HeadCell>
        <HeadCell sx={{ textAlign: "right", pr: 1 }}>Answers</HeadCell>
        <HeadCell>
          Given by
          <Box component="span" sx={NOT_FULL}>
            , last
          </Box>
        </HeadCell>
        <HeadCell sx={ONLY_FULL}>Last</HeadCell>
      </Box>
      {children}
    </Box>
  );
}
Frame.propTypes = { against: PropTypes.string, children: PropTypes.node };

export function OverviewLoading() {
  return (
    <Frame>
      <ContentSkeleton
        variant="rows"
        rows={6}
        label="Loading annotation scores"
        sx={{ px: 2 }}
      />
    </Frame>
  );
}

export default function ScoresOverview({ overview, scoreHref, now }) {
  const comparison = {
    beforeWindow: overview.before_window,
    beforeCounted: overview.before_counted,
  };
  return (
    <>
      {overview.counted_from && (
        <Typography
          role="note"
          sx={{ ...text12, color: "text.secondary", mb: 1.5 }}
        >
          This range holds more answers than one page counts. The numbers cover
          those given since {new Date(overview.counted_from).toLocaleString()}.
          Pick a shorter range for all of them.
        </Typography>
      )}
      <Frame against={`Against ${beforeText(comparison.beforeWindow)}`}>
        <Box
          component="ul"
          aria-label="Scores of this project"
          sx={{
            m: 0,
            p: 0,
            listStyle: "none",
            "& > li + li": {
              borderTop: "1px solid",
              borderColor: "border.subtle",
            },
          }}
        >
          {overview.scores.map((row) => (
            <li key={row.label.id}>
              <ScoreRow
                row={row}
                href={scoreHref(row.label.id)}
                comparison={comparison}
                now={now}
              />
            </li>
          ))}
        </Box>
      </Frame>
      {overview.unscored.length > 0 && (
        <Typography
          sx={{ ...text12, color: "text.tertiary", mt: 1.5, maxWidth: "90ch" }}
        >
          Nobody gave these{" "}
          {overview.counted_from ? "since then" : "in this range"}:{" "}
          {overview.unscored.map((label, index) => (
            <React.Fragment key={label.id}>
              {index > 0 && ", "}
              <Link
                component={RouterLink}
                to={scoreHref(label.id)}
                sx={{ ...TEXT_LINK_SX, color: "text.secondary" }}
              >
                {label.name}
              </Link>
            </React.Fragment>
          ))}
          .
        </Typography>
      )}
      {overview.labels_truncated && (
        <Typography sx={{ ...text12, color: "text.tertiary", mt: 1 }}>
          This project has more scores than are listed: the first{" "}
          {(overview.scores.length + overview.unscored.length).toLocaleString()}{" "}
          by name are.
        </Typography>
      )}
    </>
  );
}
ScoresOverview.propTypes = {
  overview: PropTypes.object.isRequired,
  scoreHref: PropTypes.func.isRequired,
  now: PropTypes.number,
};
