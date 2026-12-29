import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Link,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { panel, titleStyle } from "../TopicAttention";
import { compactCount, otherRow, otherTip } from "./liveModel";
import {
  FEELINGS,
  averageAt,
  feelHow,
  feelPool,
  feelRows,
  feelingColour,
  feelingTotals,
  namedFeelTopics,
} from "./feelModel";
import { FeelingsMeaning } from "../OutcomeBars";

// How users feel, by request (overview.js:2085-2128): one bar of every
// session by how the user felt at the end (a feeling opens its topic), then
// one row per request (What users want), its bar split by feeling, with a
// dashed line at the average, the chosen feeling's share and "↑N" where it
// is 5 points or more past the average the wrong way.

const fill = (id) => (theme) => feelingColour(theme, id);

const columns = {
  display: "grid",
  alignItems: "center",
  columnGap: 1.5,
  px: 2,
  minWidth: 0,
  gridTemplateColumns: "minmax(150px,1.35fr) minmax(135px,2.5fr) 120px",
  "@media (max-width: 800px)": {
    gridTemplateColumns: "minmax(0,1fr) auto",
    px: 1.25,
    "& .feel-bar": { gridColumn: "1 / -1", gridRow: 2, mt: 0.5 },
  },
};

// One bar split by feeling; `parts` carry each feeling's share.
function FeelBar({ parts, height, average = null, label, onPart }) {
  return (
    <Box
      className="feel-bar"
      role={onPart ? undefined : "img"}
      aria-label={onPart ? undefined : label}
      sx={{ position: "relative", display: "flex", height, minWidth: 0 }}
    >
      {parts
        .filter((part) => part.share > 0)
        .map((part) => {
          const words = `${part.label}: ${formatPercent(part.share)}`;
          const sx = {
            width: `${100 * part.share}%`,
            height: "100%",
            bgcolor: fill(part.id),
            "&:first-of-type": { borderRadius: "3px 0 0 3px" },
            "&:last-of-type": { borderRadius: "0 3px 3px 0" },
          };
          return onPart && part.topic ? (
            <Tooltip key={part.id} title={`${words}. Click to open it`} arrow>
              <ButtonBase
                component={RouterLink}
                to={onPart(part.topic)}
                aria-label={`${words} of all. Open ${part.label}`}
                sx={{
                  ...sx,
                  "&:hover, &.Mui-focusVisible": { opacity: 0.85 },
                }}
              />
            </Tooltip>
          ) : (
            <Tooltip key={part.id} title={words} arrow>
              <Box sx={sx} />
            </Tooltip>
          );
        })}
      {average !== null && (
        <Box
          aria-hidden="true"
          data-testid="feel-average"
          sx={{
            position: "absolute",
            top: -3,
            bottom: -3,
            left: `${100 * average}%`,
            borderLeft: "1px dashed",
            borderColor: "text.primary",
            pointerEvents: "none",
          }}
        />
      )}
    </Box>
  );
}
FeelBar.propTypes = {
  parts: PropTypes.array.isRequired,
  height: PropTypes.number.isRequired,
  average: PropTypes.number,
  label: PropTypes.string,
  onPart: PropTypes.func,
};

const LEGEND_LABEL = "What the colours mean";

// The picture's key is a button, as the outcome bars' is: it opens what
// each feeling means. The picture is coloured by feeling only, so the
// popover has no outcome colours and no Ended badly line
// (overview.js:553-566 with the lens filled by sentiment).
function FeelLegend({ one = "session" }) {
  const popover = usePopover();
  return (
    <>
      <Tooltip title={LEGEND_LABEL} arrow>
        <ButtonBase
          aria-label={LEGEND_LABEL}
          aria-haspopup="dialog"
          aria-expanded={Boolean(popover.open)}
          onClick={popover.onOpen}
          data-testid="feel-legend"
          sx={{
            borderRadius: "4px",
            px: 0.5,
            py: 0.25,
            "&.Mui-focusVisible": {
              outline: "2px solid",
              outlineColor: "border.focus",
              outlineOffset: 2,
            },
          }}
        >
          <Stack component="span" direction="row" alignItems="center" gap={1.5}>
            {FEELINGS.map(({ id, label }) => (
              <Stack
                key={id}
                component="span"
                direction="row"
                alignItems="center"
                gap={0.5}
              >
                <Box
                  component="span"
                  aria-hidden="true"
                  sx={{
                    width: 10,
                    height: 10,
                    borderRadius: "3px",
                    bgcolor: fill(id),
                  }}
                />
                <Typography variant="s3" color="text.secondary">
                  {label}
                </Typography>
              </Stack>
            ))}
          </Stack>
        </ButtonBase>
      </Tooltip>
      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-right"
      >
        <FeelingsMeaning one={one} />
      </CustomPopover>
    </>
  );
}
FeelLegend.propTypes = { one: PropTypes.string };

// One request's row: a link to its page, or (`to` null) plain cells.
function FeelRow({ to, label, title, children }) {
  const sx = { ...columns, width: "100%", py: 0.75, textAlign: "left" };
  if (!to)
    return (
      <Box
        data-testid="feel-other"
        title={title}
        sx={{ ...sx, color: "text.secondary" }}
      >
        {children}
      </Box>
    );
  return (
    <ButtonBase
      component={RouterLink}
      to={to}
      aria-label={label}
      sx={{
        ...sx,
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: "2px solid",
          outlineColor: "border.focus",
        },
      }}
    >
      {children}
    </ButtonBase>
  );
}
FeelRow.propTypes = {
  to: PropTypes.string,
  label: PropTypes.string.isRequired,
  title: PropTypes.string,
  children: PropTypes.node,
};

export default function LiveFeelView({
  feelings,
  feelTopics = [],
  read,
  share,
  sort = "measure",
  units = { one: "session", many: "sessions" },
  matched,
  topicPath,
}) {
  const totals = feelingTotals(feelings, feelTopics);
  const named = namedFeelTopics(feelTopics);
  const data = read?.data;
  const average = data?.totals?.measure?.value;
  // The sessions in none of the requests are a row too, so the rows add up
  // to the bar over them.
  const other = otherRow(data);
  const rows = feelRows(
    [...(data?.topics ?? []), ...(other ? [other] : [])],
    share,
    average,
  );
  const line = averageAt(share, average);
  const word = share.feeling;
  // The bars and shares are of the sessions a feeling was read in: where that
  // is not all of them, each count says so.
  const pool = feelPool(totals.total, matched, units.many);
  const how = feelHow(share, sort, average, units.many, pool.words);
  let body;
  if (read?.isError)
    body = (
      <Alert
        severity="warning"
        sx={{ mx: 2, mb: 2 }}
        action={<Button onClick={() => read.refetch?.()}>Retry</Button>}
      >
        Could not read how users feel by request.
      </Alert>
    );
  else if (!data)
    body = (
      <Stack gap={1} sx={{ px: 2, pb: 2 }}>
        {[0, 1, 2, 3].map((i) => (
          <Skeleton key={i} variant="rounded" height={24} />
        ))}
      </Stack>
    );
  else if (!rows.length)
    body = (
      <Typography variant="s1" color="text.secondary" sx={{ px: 2, pb: 2 }}>
        {`No requests with ${units.many} in this period.`}
      </Typography>
    );
  else
    body = (
      <>
        <Box
          sx={{
            ...columns,
            py: 0.75,
            typography: "s3",
            color: "text.secondary",
          }}
        >
          <Box>Request</Box>
          <Box
            className="feel-bar"
            sx={{ display: "flex", justifyContent: "space-between" }}
          >
            <span>0%</span>
            <span>50%</span>
            <span>100%</span>
          </Box>
          <Box sx={{ textAlign: "right" }}>{share.label}</Box>
        </Box>
        <Box sx={{ pb: 1 }}>
          {rows.map((row) => (
            <FeelRow
              key={row.topic.id}
              // Those in none of the requests have no page to open.
              to={row.topic === other ? null : topicPath(row.topic)}
              label={`${row.topic.name}: ${formatPercent(row.value)} ${word}`}
              title={
                row.topic === other ? otherTip("want", units.many) : undefined
              }
            >
              <Stack
                direction="row"
                alignItems="baseline"
                gap={0.75}
                sx={{ minWidth: 0 }}
              >
                <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
                  {row.topic.name}
                </Typography>
                <Typography
                  variant="s3"
                  color="text.secondary"
                  data-testid="feel-count"
                  title={
                    row.read < row.topic.sessions
                      ? `${formatCount(row.read)} of these ${formatCount(row.topic.sessions)} ${units.many} have a feeling: the bar and its share are of those`
                      : undefined
                  }
                  sx={{ whiteSpace: "nowrap" }}
                >
                  {row.read < row.topic.sessions
                    ? `${compactCount(row.read)} of ${compactCount(row.topic.sessions)}`
                    : compactCount(row.topic.sessions)}
                </Typography>
              </Stack>
              <FeelBar
                parts={row.parts}
                height={16}
                average={line}
                label={row.parts
                  .map((part) => `${part.label} ${formatPercent(part.share)}`)
                  .join(", ")}
              />
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="flex-end"
                gap={0.75}
              >
                <Typography variant="s1" sx={{ fontWeight: 600 }}>
                  {formatPercent(row.value)}
                </Typography>
                {row.callOut !== null && (
                  <Tooltip
                    arrow
                    title={`${row.callOut} points ${share.feeling === "satisfied" ? "below" : "above"} the average across ${pool.words} (${formatPercent(average)})`}
                  >
                    <Box
                      component="span"
                      data-testid="feel-call-out"
                      sx={{
                        typography: "s3",
                        fontWeight: 600,
                        color: "status.danger.fg",
                      }}
                    >
                      {/* No arrow: those are changes since last week. */}
                      {`${share.feeling === "satisfied" ? "−" : "+"}${row.callOut} vs avg`}
                    </Box>
                  </Tooltip>
                )}
              </Stack>
            </FeelRow>
          ))}
        </Box>
      </>
    );
  return (
    <Box
      component="section"
      aria-label="How users feel, by request"
      sx={{ ...panel, fontVariantNumeric: "tabular-nums" }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={2}
        rowGap={0.5}
        sx={{ px: 2, pt: 1.5, pb: 1 }}
      >
        <Tooltip title={how} arrow describeChild placement="bottom-start">
          <Stack
            direction="row"
            alignItems="center"
            gap={0.5}
            tabIndex={0}
            sx={{ flex: 1, minWidth: 0 }}
          >
            <Typography component="h2" sx={titleStyle}>
              How users feel, by request
            </Typography>
            <Iconify
              icon="solar:info-circle-linear"
              width={13}
              aria-hidden
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
          </Stack>
        </Tooltip>
        <FeelLegend one={units.one} />
      </Stack>
      {totals.total > 0 && (
        <Box
          sx={{ ...columns, py: 1, borderBottom: 1, borderColor: "divider" }}
          data-testid="feel-all"
        >
          <Typography variant="s1" title={pool.tip} sx={{ fontWeight: 600 }}>
            {pool.label}
          </Typography>
          <FeelBar
            parts={totals.parts}
            height={24}
            onPart={(topic) => topicPath(topic)}
          />
          <Typography variant="s1" sx={{ fontWeight: 600, textAlign: "right" }}>
            {Number.isFinite(average) ? formatPercent(average) : "–"}
          </Typography>
        </Box>
      )}
      {body}
      {named.length > 0 && (
        <Stack
          direction="row"
          flexWrap="wrap"
          columnGap={1.5}
          rowGap={0.5}
          data-testid="feel-topics"
          sx={{
            px: 2,
            py: 1,
            borderTop: 1,
            borderColor: "divider",
            typography: "s1",
            color: "text.secondary",
          }}
        >
          <span>Topics by feeling</span>
          {named.map((topic) => (
            <Link key={topic.id} component={RouterLink} to={topicPath(topic)}>
              {`${topic.name} (${formatCount(topic.sessions)})`}
            </Link>
          ))}
        </Stack>
      )}
    </Box>
  );
}

LiveFeelView.propTypes = {
  // The feel grouping's totals: every session in scope by feeling.
  feelings: PropTypes.object,
  // The feel grouping's topics, each feeling's own page.
  feelTopics: PropTypes.array,
  // What users want read with the chosen feeling's share as its measure.
  read: PropTypes.object,
  // The chosen share (feelModel's FEEL_SHARES).
  share: PropTypes.object.isRequired,
  // The sort in use (feelSortId): "measure", "sessions" or "name".
  sort: PropTypes.string,
  units: PropTypes.object,
  // Every session in scope, with a feeling or without.
  matched: PropTypes.number,
  // (topic) => its live page.
  topicPath: PropTypes.func.isRequired,
};
