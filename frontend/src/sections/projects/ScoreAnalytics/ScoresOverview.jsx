import React from "react";
import PropTypes from "prop-types";
import { Box, Link, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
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

// Every score of the project, a row each: what people said, how the answers
// spread, what changed, who gave it. A row opens its score, so to a screen
// reader this is a list of links and each says its row. From md up the rows
// stand in columns; on a phone each stacks.

const COLUMNS = {
  md: "minmax(130px, 1.1fr) minmax(170px, 1.3fr) 120px 128px 64px minmax(110px, 1fr) 76px",
};
const TONES = {
  good: { color: "status.success.fg", fontWeight: 500 },
  bad: { color: "status.danger.fg", fontWeight: 500 },
  known: { color: "text.primary", fontWeight: 500 },
  quiet: { color: "text.tertiary" },
};
const ROW_SX = {
  display: "grid",
  gridTemplateColumns: { xs: "minmax(0, 1fr) auto", md: COLUMNS.md },
  columnGap: { xs: 1.5, md: 2 },
  rowGap: { xs: 0.25, md: 0 },
  alignItems: "center",
  px: { xs: 1.5, md: 2 },
};
const HIDE_ON_PHONE = { display: { xs: "none", md: "block" } };

const text12 = { fontSize: 12, lineHeight: "18px" };

function HeadCell({ children, right }) {
  return (
    <Typography
      variant="caption"
      sx={{ color: "text.tertiary", textAlign: right ? "right" : "left" }}
    >
      {children}
    </Typography>
  );
}
HeadCell.propTypes = { children: PropTypes.node, right: PropTypes.bool };

function Said({ row }) {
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
Said.propTypes = { row: PropTypes.object.isRequired };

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
        plural(row.n, "score"),
        change.text,
        `given by ${givers.join(", ")}`,
        `last ${last}`,
      ].join(". ")}
      data-testid="score-row"
      sx={{
        ...ROW_SX,
        minHeight: { md: 44 },
        py: { xs: 1.25, md: 0.5 },
        color: "inherit",
        textDecoration: "none",
        "&:hover": { bgcolor: "action.hover" },
        ...FOCUS_SX,
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          minWidth: 0,
          gridColumn: { xs: 1, md: "auto" },
        }}
      >
        <ScoreTypeIcon type={row.label.type} />
        <OverflowTooltip title={row.label.name}>
          <Typography noWrap sx={{ ...text12, fontWeight: 500 }}>
            {row.label.name}
          </Typography>
        </OverflowTooltip>
      </Box>
      <Box
        sx={{
          minWidth: 0,
          gridColumn: { xs: "1 / 3", md: isText ? "2 / 4" : "auto" },
          gridRow: { xs: 2, md: "auto" },
        }}
      >
        <Said row={row} />
      </Box>
      {!isText && (
        <Box
          sx={{
            gridColumn: { xs: "1 / 3", md: "auto" },
            gridRow: { xs: 3, md: "auto" },
            my: { xs: 0.5, md: 0 },
          }}
        >
          <MiniSpread row={row} />
        </Box>
      )}
      <Box
        sx={{
          gridColumn: { xs: 1, md: "auto" },
          gridRow: { xs: 4, md: "auto" },
        }}
      >
        <CustomTooltip show describeChild title={change.hint}>
          <Typography
            component="span"
            sx={{ ...text12, ...TONES[change.tone] }}
          >
            {change.text}
          </Typography>
        </CustomTooltip>
      </Box>
      <Typography
        sx={{
          ...text12,
          textAlign: "right",
          fontVariantNumeric: "tabular-nums",
          gridColumn: { xs: 2, md: "auto" },
          gridRow: { xs: 1, md: "auto" },
        }}
      >
        {row.n.toLocaleString()}
        <Box
          component="span"
          sx={{ display: { md: "none" }, color: "text.tertiary" }}
        >
          {row.n === 1 ? " score" : " scores"}
        </Box>
      </Typography>
      <Box sx={{ minWidth: 0, ...HIDE_ON_PHONE }}>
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
      </Box>
      <Typography
        noWrap
        sx={{
          ...text12,
          color: "text.tertiary",
          textAlign: { xs: "right", md: "left" },
          gridColumn: { xs: 2, md: "auto" },
          gridRow: { xs: 4, md: "auto" },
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

/** What is on the page, in a sentence. */
export function OverviewLead({ overview }) {
  const givers = giversText(overview, true);
  return (
    <Typography
      component="p"
      sx={{
        fontSize: 13,
        lineHeight: "20px",
        maxWidth: "100ch",
        textWrap: "pretty",
        color: "text.secondary",
      }}
    >
      <Box component="span" sx={{ color: "text.primary", fontWeight: 600 }}>
        {plural(overview.n, "score")}
      </Box>{" "}
      on {itemsText(overview.items)}, given by {list(givers)}.
    </Typography>
  );
}
OverviewLead.propTypes = { overview: PropTypes.object.isRequired };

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
          This range holds more scores than one page counts. The numbers cover
          those given since {new Date(overview.counted_from).toLocaleString()}.
          Pick a shorter range for all of them.
        </Typography>
      )}
      <Box
        sx={{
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
            display: { xs: "none", md: "grid" },
            minHeight: TABLE_HEADER_HEIGHT.default,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <HeadCell>Score</HeadCell>
          <HeadCell>What they said</HeadCell>
          <HeadCell>Spread</HeadCell>
          <HeadCell>
            <CustomTooltip
              show
              describeChild
              title={`Against ${beforeText(comparison.beforeWindow)}`}
            >
              <span>Change</span>
            </CustomTooltip>
          </HeadCell>
          <HeadCell right>Scores</HeadCell>
          <HeadCell>Given by</HeadCell>
          <HeadCell>Last</HeadCell>
        </Box>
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
      </Box>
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
