import React, { useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Link as RouterLink } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Chip,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import SideDrawer from "src/components/side-drawer";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar, { OutcomeLegend } from "../OutcomeBars";
import { topicsKeys } from "../api/topicsKeys";
import { topicRetry } from "../api/topicApi";
import { topicListName, topicSessionsLink } from "../topicSessionsLink";
import { Turn } from "../topic/TopicConversations";

// The live Heatmap, as the design draws it: which requests hit which
// failures. Rows are what users want, columns where the AI fell short; a
// cell is the share of that request's sessions that fell short that way,
// darker red for a bigger share and blank under 4%. The three biggest pairs
// lead as tiles; a cell or tile opens the pair in a drawer (how it ended,
// three examples, Open topic, Open in Sessions); row and column names open
// their topics.

const MIN_SHARE = 0.04;
const CAPTION = `Rows: what users want. Columns: where the AI fell short. Darker red = a bigger part of that request is hurt. Cells under ${Math.round(MIN_SHARE * 100)}% stay blank.`;
const OUTCOME_WORDS = {
  resolved: "Resolved",
  partial: "Partly resolved",
  escalated: "Escalated",
  unresolved: "Unresolved",
  unclear: "Unclear",
};

const isOther = (item) =>
  !item?.topic_id ||
  String(item?.name ?? "")
    .trim()
    .toLowerCase() === "other";

/** The items in their order, the catch-all Other moved last. */
const lastOther = (items) => [
  ...items.filter((item) => !isOther(item)),
  ...items.filter(isOther),
];

const post = (url, body, signal) =>
  axios
    .post(url, body, { signal })
    .then((response) => response?.data?.result ?? null);

function useCross(scope, enabled = true) {
  const body = {
    project_id: scope.project_id,
    start: scope.start,
    end: scope.end,
    filters: scope.filters ?? [],
    rows_lens: "want",
    cols_lens: "short",
  };
  return useQuery({
    queryKey: [
      ...topicsKeys.cross(scope.project_id),
      body.start,
      body.end,
      JSON.stringify(body.filters),
    ],
    queryFn: ({ signal }) =>
      post(apiPath("/tracer/topics/cross/"), body, signal),
    enabled: Boolean(scope.project_id) && enabled,
    retry: topicRetry,
    staleTime: 60 * 1000,
    meta: { errorHandled: true },
  });
}

function useCrossCell(scope, pair) {
  const body = pair && {
    project_id: scope.project_id,
    start: scope.start,
    end: scope.end,
    filters: scope.filters ?? [],
    row_topic_id: pair.row.topic_id,
    col_topic_id: pair.col.topic_id,
  };
  return useQuery({
    queryKey: [
      ...topicsKeys.cross(scope.project_id),
      "cell",
      pair?.row.topic_id ?? null,
      pair?.col.topic_id ?? null,
      scope.start,
      scope.end,
      JSON.stringify(scope.filters ?? []),
    ],
    queryFn: ({ signal }) =>
      post(apiPath("/tracer/topics/cross/cell/"), body, signal),
    enabled: Boolean(body),
    retry: topicRetry,
    staleTime: 60 * 1000,
    meta: { errorHandled: true },
  });
}

/** One pair, read in a drawer: how it ended, three examples, the ways on. */
function PairDrawer({ scope, pair, units, unit, topicPath, onClose, labels }) {
  const query = useCrossCell(scope, pair);
  const data = query.data;
  const title = `${pair.row.name} × ${pair.col.name}`;
  const sessions = topicSessionsLink({
    projectId: scope.project_id,
    unit,
    lens: "want",
    topicId: pair.row.topic_id,
    name: pair.row.name,
    back: topicPath({ id: pair.row.topic_id, lens: "want" }),
    range: { start: scope.start, end: scope.end },
  });
  const total = data?.sessions ?? pair.sessions;
  const share = Number.isFinite(pair.share)
    ? ` · ${formatPercent(pair.share)} of ${pair.row.name}`
    : "";
  const subtitle = `${formatCount(total)} ${units}${share}`;
  return (
    <SideDrawer
      open
      onClose={onClose}
      PaperProps={{ "aria-label": title, sx: { p: 2.5 } }}
    >
      <Stack direction="row" alignItems="flex-start" gap={1} sx={{ mb: 2 }}>
        <Stack sx={{ flex: 1, minWidth: 0 }}>
          <Typography component="h2" variant="m2">
            {title}
          </Typography>
          <Typography variant="s1" color="text.secondary">
            {subtitle}
          </Typography>
        </Stack>
        <Button color="inherit" size="small" onClick={onClose}>
          Close
        </Button>
      </Stack>
      {query.isError ? (
        <Alert
          severity="warning"
          action={<Button onClick={() => query.refetch()}>Retry</Button>}
        >
          Could not read this pair.
        </Alert>
      ) : query.isLoading || !data ? (
        <Skeleton variant="rounded" height={200} />
      ) : (
        <Stack gap={2}>
          <Stack gap={1}>
            <Typography variant="s1" color="text.secondary">
              How they ended
            </Typography>
            <OutcomeBar
              topic={{
                name: title,
                sessions: data.sessions || 1,
                outcomes: data.outcomes,
              }}
              max={data.sessions || 1}
              labels={labels}
            />
            <OutcomeLegend
              topics={[
                {
                  name: title,
                  sessions: data.sessions || 0,
                  outcomes: data.outcomes,
                },
              ]}
              live
              labels={labels}
            />
          </Stack>
          <Stack gap={1}>
            <Typography variant="s1" color="text.secondary">
              Example conversations
            </Typography>
            {(data.examples ?? []).map((item) => (
              <Stack
                key={item.unit_id}
                gap={0.75}
                sx={{
                  p: 1.25,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                }}
              >
                <Stack direction="row" alignItems="center" gap={1}>
                  <Chip
                    size="small"
                    label={
                      labels?.[item.outcome] ||
                      OUTCOME_WORDS[item.outcome] ||
                      item.outcome
                    }
                  />
                  <Box sx={{ flex: 1 }} />
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    component={RouterLink}
                    to={topicPath(
                      { id: pair.row.topic_id, lens: "want" },
                      item.unit_id,
                    )}
                  >
                    Open
                  </Button>
                </Stack>
                <Turn who="user" text={item.ask || item.summary || ""} />
                {item.broke_reply && (
                  <Turn
                    who="agent"
                    text={item.broke_reply}
                    broke={item.broke_turn != null}
                  />
                )}
              </Stack>
            ))}
          </Stack>
        </Stack>
      )}
      <Stack
        direction="row"
        justifyContent="flex-end"
        gap={1}
        sx={{ mt: "auto", pt: 2 }}
      >
        <Button
          variant="outlined"
          color="inherit"
          component={RouterLink}
          to={topicPath({ id: pair.col.topic_id, lens: "short" })}
        >
          Open topic
        </Button>
        {sessions && (
          <Button variant="contained" component={RouterLink} to={sessions}>
            Open in {topicListName(unit)}
          </Button>
        )}
      </Stack>
    </SideDrawer>
  );
}
PairDrawer.propTypes = {
  scope: PropTypes.object.isRequired,
  pair: PropTypes.object.isRequired,
  units: PropTypes.string,
  unit: PropTypes.string,
  topicPath: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  labels: PropTypes.object,
};

export default function LiveCrossView({
  scope,
  unit = "sessions",
  units = "sessions",
  labels,
  topicPath,
}) {
  const query = useCross(scope);
  const [pair, setPair] = useState(null);
  const data = query.data;
  const byPair = new Map(
    (data?.cells ?? []).map((cell) => [`${cell.row}|${cell.col}`, cell]),
  );
  // A request with no cell over the floor is counted in the footer ("N
  // requests: no standout"), not drawn as an empty row. The catch-all Other
  // sits last on both axes.
  const standsOut = (row) =>
    (data?.cells ?? []).some(
      (cell) => cell.row === row.topic_id && cell.share_of_row >= MIN_SHARE,
    );
  const rows = lastOther(
    (data?.rows ?? []).filter((row) => row.topic_id && standsOut(row)),
  );
  const cols = lastOther(data?.cols ?? []);
  const named = (data?.cells ?? []).filter((cell) => cell.row != null);
  const top = Math.max(0.01, ...named.map((cell) => cell.share_of_row));
  const rowOf = new Map(rows.map((row) => [row.topic_id, row]));
  const colOf = new Map(cols.map((col) => [col.topic_id, col]));
  const open = (cell) =>
    setPair({
      row: rowOf.get(cell.row),
      col: colOf.get(cell.col),
      sessions: cell.sessions,
      share: cell.share_of_row,
    });
  const quiet = Number(data?.no_standout_rows) || 0;
  // The footer's tooltip names the quiet requests where the read lists them.
  const quietNames = (data?.rows ?? [])
    .filter((row) => row.topic_id && !standsOut(row))
    .map((row) => row.name)
    .filter(Boolean);
  const quietTip = quietNames.length
    ? `No single failure stands out in ${quietNames.join(", ")}: each one is under ${Math.round(MIN_SHARE * 100)}% of the request.`
    : `No single failure reaches ${Math.round(MIN_SHARE * 100)}% of these requests.`;
  if (query.isError)
    return (
      <Alert
        severity="warning"
        sx={{ m: 2 }}
        action={<Button onClick={() => query.refetch()}>Retry</Button>}
      >
        Could not read which requests hit which failures.
      </Alert>
    );
  if (query.isLoading || !data)
    return <Skeleton variant="rounded" height={240} sx={{ m: 2 }} />;
  if (!rows.length || !cols.length)
    return (
      <Typography variant="s1" color="text.secondary" sx={{ p: 2 }}>
        No requests met a failure in this time range.
      </Typography>
    );
  return (
    <Stack
      gap={2}
      sx={{ p: 2 }}
      component="section"
      aria-label="Which requests hit which failures"
    >
      <Stack direction="row" alignItems="center" gap={2} flexWrap="wrap">
        <Typography variant="s1" color="text.secondary" sx={{ flex: 1 }}>
          {CAPTION}
        </Typography>
        {/* How dark a cell is: a small part of the request to a big one. */}
        <Stack
          direction="row"
          alignItems="center"
          gap={0.75}
          data-testid="cross-legend"
        >
          <Typography variant="s3" color="text.secondary">
            Small
          </Typography>
          {[0.15, 0.4, 0.72].map((strength) => (
            <Box
              key={strength}
              aria-hidden="true"
              sx={{
                width: 14,
                height: 10,
                borderRadius: "2px",
                bgcolor: (theme) => alpha(theme.palette.error.main, strength),
              }}
            />
          ))}
          <Typography variant="s3" color="text.secondary">
            Big
          </Typography>
        </Stack>
      </Stack>
      {(data.top_pairs ?? []).length > 0 && (
        <Box
          sx={{
            display: "grid",
            gap: 1.5,
            gridTemplateColumns: {
              xs: "1fr",
              md: "repeat(3,minmax(0,1fr))",
            },
          }}
        >
          {data.top_pairs.slice(0, 3).map((cell) => {
            const name = `${rowOf.get(cell.row)?.name} × ${colOf.get(cell.col)?.name}`;
            const share = Math.max(0, Math.min(1, cell.share_of_row || 0));
            return (
              <ButtonBase
                key={`${cell.row}|${cell.col}`}
                onClick={() => open(cell)}
                data-testid="cross-tile"
                sx={{
                  p: 1.5,
                  display: "flex",
                  flexDirection: "column",
                  alignItems: "stretch",
                  gap: 0.75,
                  textAlign: "left",
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
                }}
              >
                <Stack direction="row" alignItems="baseline" gap={0.5}>
                  <Typography
                    component="span"
                    variant="m1"
                    sx={{ fontWeight: 600 }}
                  >
                    {formatCount(cell.sessions)}
                  </Typography>
                  <Typography
                    component="span"
                    variant="s3"
                    color="text.secondary"
                  >
                    {units}
                  </Typography>
                </Stack>
                <Typography component="div" variant="s1" noWrap title={name}>
                  {name}
                </Typography>
                {/* The share names its request ("33% of Refund status"). */}
                <Tooltip
                  title={`${formatPercent(cell.share_of_row)} of ${rowOf.get(cell.row)?.name ?? "the request"}`}
                  arrow
                  describeChild
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    gap={1}
                    data-testid="cross-tile-share"
                  >
                    <Box
                      aria-hidden="true"
                      sx={{
                        flex: 1,
                        height: 6,
                        borderRadius: "3px",
                        bgcolor: "action.hover",
                        overflow: "hidden",
                      }}
                    >
                      <Box
                        data-testid="cross-tile-bar"
                        sx={{
                          width: `${Math.round(share * 1000) / 10}%`,
                          height: "100%",
                          bgcolor: "error.main",
                        }}
                      />
                    </Box>
                    <Typography
                      component="span"
                      variant="s3"
                      color="error.main"
                    >
                      {formatPercent(cell.share_of_row)}
                    </Typography>
                  </Stack>
                </Tooltip>
              </ButtonBase>
            );
          })}
        </Box>
      )}
      <Box sx={{ overflowX: "auto" }}>
        <Box
          component="table"
          sx={{ borderCollapse: "separate", borderSpacing: 3, minWidth: 480 }}
        >
          <thead>
            <tr>
              <Box component="th" />
              {cols.map((col) => (
                <Box component="th" key={col.topic_id} sx={{ px: 0.5 }}>
                  <ButtonBase
                    component={RouterLink}
                    to={topicPath({ id: col.topic_id, lens: "short" })}
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {col.name}
                  </ButtonBase>
                </Box>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={row.topic_id ?? "other"}>
                <Box
                  component="th"
                  scope="row"
                  sx={{ textAlign: "left", pr: 1, whiteSpace: "nowrap" }}
                >
                  {row.topic_id ? (
                    <ButtonBase
                      component={RouterLink}
                      to={topicPath({ id: row.topic_id, lens: "want" })}
                      sx={{ typography: "s1" }}
                    >
                      {row.name}
                    </ButtonBase>
                  ) : (
                    <Typography variant="s1" color="text.secondary">
                      {row.name}
                    </Typography>
                  )}
                </Box>
                {cols.map((col) => {
                  const cell = byPair.get(`${row.topic_id}|${col.topic_id}`);
                  const shown =
                    cell && row.topic_id && cell.share_of_row >= MIN_SHARE;
                  const level = shown
                    ? Math.pow(cell.share_of_row / top, 0.75)
                    : 0;
                  const tip = cell
                    ? `${row.name} × ${col.name} · ${formatCount(cell.sessions)} ${units} (${formatPercent(cell.share_of_row)} of ${row.name})`
                    : `${row.name} × ${col.name} · none`;
                  const tint = (theme) =>
                    shown
                      ? alpha(theme.palette.error.main, 0.12 + 0.6 * level)
                      : theme.palette.action.hover;
                  return (
                    <Box
                      component="td"
                      key={col.topic_id}
                      data-shown={shown ? "true" : undefined}
                      sx={{
                        p: 0,
                        height: 32,
                        minWidth: 44,
                        borderRadius: "4px",
                        bgcolor: tint,
                      }}
                    >
                      <Tooltip title={tip} arrow describeChild>
                        {shown ? (
                          <ButtonBase
                            aria-label={tip}
                            onClick={() => open(cell)}
                            sx={{
                              width: "100%",
                              height: 32,
                              borderRadius: "4px",
                              typography: "s3",
                              fontWeight: level > 0.5 ? 600 : 400,
                            }}
                          >
                            {formatCount(cell.sessions)}
                          </ButtonBase>
                        ) : (
                          <Box sx={{ height: 32 }} />
                        )}
                      </Tooltip>
                    </Box>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </Box>
      </Box>
      {quiet > 0 && (
        <Tooltip title={quietTip} arrow describeChild placement="top-start">
          <Typography
            variant="s1"
            color="text.secondary"
            data-testid="cross-quiet"
            sx={{ alignSelf: "flex-start" }}
          >
            {quiet} {quiet === 1 ? "request" : "requests"}: no standout
          </Typography>
        </Tooltip>
      )}
      {pair?.row && pair?.col && (
        <PairDrawer
          scope={scope}
          pair={pair}
          units={units}
          unit={unit}
          topicPath={topicPath}
          labels={labels}
          onClose={() => setPair(null)}
        />
      )}
    </Stack>
  );
}
LiveCrossView.propTypes = {
  // {project_id, start, end, filters}
  scope: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.string,
  labels: PropTypes.object,
  // (topic {id, lens}, example?) → its page's address.
  topicPath: PropTypes.func.isRequired,
};
