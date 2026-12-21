import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  ButtonBase,
  Chip,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { ROW_HEIGHT } from "src/theme/sizes";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar, {
  OutcomeLegend,
} from "src/sections/topics/explore/OutcomeBars";
import { compactCount } from "src/sections/topics/explore/live/liveModel";
import { DailyBars } from "src/sections/topics/explore/live/customize/customizeParts";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import AddToDashboardButton from "./AddToDashboardButton";
import { rememberProject } from "./hubContext";
import { HUB_TABS, hubPath, projectKindLabel } from "./insightsHubLinks";
import {
  changeText,
  measureText,
  orgTopicPath,
  outcomeTopic,
  pointsText,
  topicsPending,
} from "./orgOverviewModel";

// Insights › Topics with the project picker on "All projects": every
// project with what Topics found in it this week, the topics several
// agents share, and the biggest movers across them. Clicking a project
// opens its Topics; clicking a topic opens it in its project.

const title = { typography: "m3", fontWeight: 600 };

// "183,123 sessions this week · 171,557 last week", in the project's unit.
function weekTip(row) {
  if (row.sessions == null) return "";
  const many = row.unit_label?.many ?? "sessions";
  const now = `${formatCount(row.sessions)} ${many} this week`;
  if (row.previous_sessions == null) return now;
  return `${now} · ${formatCount(row.previous_sessions)} last week`;
}

// A change of a point or more; one the data can't tell from noise is drawn
// muted rather than hidden.
function DeltaChip({ delta, good, label, muted = false }) {
  if (!Number.isFinite(delta) || Math.round(delta * 100) === 0) return null;
  let color = good ? "status.success.solid" : "status.danger.solid";
  if (muted) color = "text.secondary";
  const chip = (
    <Chip
      size="small"
      label={label ?? pointsText(delta)}
      sx={{ color, bgcolor: "action.hover" }}
    />
  );
  if (!muted) return chip;
  return (
    <Tooltip arrow title="Within this project's normal ups and downs">
      {chip}
    </Tooltip>
  );
}
DeltaChip.propTypes = {
  delta: PropTypes.number,
  good: PropTypes.bool,
  label: PropTypes.string,
  muted: PropTypes.bool,
};

// The measure a day, as a line in the colour of the change.
function Spark({ values, tone }) {
  const theme = useTheme();
  const points = values.filter((v) => Number.isFinite(v));
  if (points.length < 2) return <Box sx={{ width: 120 }} />;
  const low = Math.min(...points);
  const high = Math.max(...points);
  const span = high - low || 1;
  const step = 120 / (values.length - 1);
  const coords = [];
  values.forEach((v, i) => {
    if (!Number.isFinite(v)) return;
    coords.push(`${i * step},${28 - ((v - low) / span) * 24}`);
  });
  const path = coords.join(" ");
  const color =
    tone === "good"
      ? theme.palette.status.success.solid
      : theme.palette.status.danger.solid;
  return (
    <Box component="svg" width={120} height={30} aria-hidden="true">
      <polyline points={path} fill="none" stroke={color} strokeWidth={1.5} />
    </Box>
  );
}
Spark.propTypes = {
  values: PropTypes.arrayOf(PropTypes.number).isRequired,
  tone: PropTypes.string,
};

// A cell whose words are still being read: a line of text's place, so the
// row keeps its height and nothing moves when they land.
function PendingText({ width }) {
  return (
    <Skeleton
      variant="text"
      width={width}
      sx={{ typography: "s1", display: "inline-block" }}
      data-testid="org-topics-pending"
    />
  );
}
PendingText.propTypes = { width: PropTypes.number.isRequired };

// At most this many shared topics and movers come with the full read.
const SHARED_GROUPS = 6;
const MOVERS = 5;

// A section the full read fills in (Shared across agents, Biggest movers),
// held in place while only the counts are in: its heading and as many rows
// as the last read showed, so the page below the table does not jump.
function HeldSection({ id, label, rows, rowHeight }) {
  return (
    <Box component="section" aria-labelledby={id} aria-busy="true">
      <Typography id={id} component="h2" sx={{ ...title, mb: 1.5 }}>
        {label}
      </Typography>
      <Stack
        sx={{ border: 1, borderColor: "divider", borderRadius: "8px" }}
        data-testid="org-section-held"
      >
        {Array.from({ length: rows }, (_, i) => (
          <Box
            key={i}
            sx={{
              px: 2,
              py: 1.25,
              borderTop: i ? 1 : 0,
              borderColor: "divider",
            }}
          >
            <Skeleton variant="rounded" height={rowHeight} />
          </Box>
        ))}
      </Stack>
    </Box>
  );
}
HeldSection.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  rows: PropTypes.number.isRequired,
  rowHeight: PropTypes.number.isRequired,
};

// The one thing worth a look in a project, "No match" when the filters
// match nothing in it, else "Nothing new".
function WorthALook({ row, pending }) {
  if (pending) return <PendingText width={160} />;
  if (!row.worth_a_look) {
    return (
      <Typography variant="s1" color="text.tertiary">
        {row.matched === false ? "No match" : "Nothing new"}
      </Typography>
    );
  }
  return (
    <Stack direction="row" alignItems="center" gap={0.75}>
      <Tooltip arrow title={row.worth_a_look.tooltip || ""}>
        <Typography variant="s1" noWrap sx={{ minWidth: 0 }}>
          {row.worth_a_look.text}
        </Typography>
      </Tooltip>
      {row.worth_a_look.kind === "regression" && (
        <DeltaChip
          delta={row.worth_a_look.delta}
          good={row.worth_a_look.delta > 0}
        />
      )}
    </Stack>
  );
}
WorthALook.propTypes = {
  row: PropTypes.object.isRequired,
  pending: PropTypes.bool,
};

// The project's new topics this week, with what waits in review.
function NewTopics({ row, pending }) {
  if (pending) return <PendingText width={24} />;
  if (!row.new_topics) return "–";
  return (
    <Tooltip
      arrow
      title={`${formatCount(row.new_topics)} new this week, ${formatCount(row.suggested ?? 0)} suggested and waiting in Review new topics`}
    >
      <Chip size="small" label={row.new_topics} />
    </Tooltip>
  );
}
NewTopics.propTypes = {
  row: PropTypes.object.isRequired,
  pending: PropTypes.bool,
};

export default function OrgOverview({
  data,
  range,
  kinds = null,
  filtered = false,
  counting = false,
  partial = false,
  held = null,
  filters = null,
  chips = null,
}) {
  const navigate = useNavigate();
  const { currentWorkspaceId } = useWorkspace() ?? {};
  const projects = data?.projects ?? [];
  // Chat, Agent or Voice, as the project picker names each project.
  const kindOf = (row) =>
    projectKindLabel(kinds?.get(String(row.project_id)), row.source);
  const total = data?.total?.sessions ?? 0;
  // With filters, what they keep of every project's week, added up.
  const matched = filtered ? data?.total?.matched_sessions : null;
  // While the filtered read is on its way, the rows shown are the last
  // read's: their match count is not the filters', so none is printed.
  let counted = `${compactCount(total)} this week`;
  if (filtered && counting) counted = "Counting…";
  else if (Number.isFinite(matched))
    counted = `${compactCount(matched)} of ${compactCount(total)} this week`;
  // Every shared topic's part, for the outcome key beside the section.
  const sharedParts = (data?.shared_topics ?? [])
    .flatMap((shared) => shared.per_project ?? [])
    .map((part) => outcomeTopic(part.name, part.outcomes))
    .filter(Boolean);
  // Success is each project's own main measure: the header says which.
  const measures = projects
    .filter((row) => row.measure?.label)
    .map((row) => `${row.name} · ${row.measure.label}`);
  // An open from All projects says how to get back to it.
  const open = (projectId, name, to) => {
    rememberProject(currentWorkspaceId, projectId);
    navigate(to ?? hubPath(projectId, HUB_TABS.TOPICS));
    enqueueSnackbar(
      `Showing ${name}. The selector above switches back to All projects.`,
      { variant: "info" },
    );
  };
  // A topic opens on its live page in its own project, over this page's
  // week against the week before, so it shows the numbers its row shows.
  const openTopic = (part) => {
    open(part.project_id, part.project_name, orgTopicPath(part, range));
  };
  return (
    <Stack gap={4} sx={{ px: { xs: 1.5, sm: 3 }, py: 2.5 }}>
      {chips}
      <Box component="section" aria-labelledby="org-projects">
        <Stack direction="row" alignItems="center" gap={1} sx={{ mb: 1.5 }}>
          <Typography id="org-projects" component="h2" sx={title}>
            Projects
          </Typography>
          <Box sx={{ flex: 1 }} />
          <Tooltip
            arrow
            title={`Every agent in one view. Topics runs on its own in each project. ${formatCount(total)} sessions, runs and calls this week across ${projects.length} projects.`}
          >
            <Stack
              direction="row"
              alignItems="center"
              gap={0.75}
              data-testid="org-total"
            >
              <Box
                aria-hidden="true"
                sx={{
                  width: 8,
                  height: 8,
                  borderRadius: "50%",
                  bgcolor: "status.success.solid",
                }}
              />
              <Typography variant="s1" color="text.secondary">
                {counted}
              </Typography>
            </Stack>
          </Tooltip>
          <AddToDashboardButton
            view="org_overview"
            params={filters?.length ? { filters } : {}}
          />
        </Stack>
        <Box sx={{ overflowX: "auto" }}>
          <Table size="small" sx={{ minWidth: 900 }}>
            <TableHead>
              <TableRow>
                <TableCell>Project</TableCell>
                <TableCell>This week</TableCell>
                <TableCell>How it ended</TableCell>
                <TableCell>
                  {measures.length > 0 ? (
                    <Tooltip
                      arrow
                      describeChild
                      title={`Each project's main measure: ${measures.join("; ")}`}
                    >
                      <Box component="span" tabIndex={0}>
                        Success
                      </Box>
                    </Tooltip>
                  ) : (
                    "Success"
                  )}
                </TableCell>
                <TableCell>Worth a look</TableCell>
                <TableCell align="right">New topics</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {projects.map((row) => {
                const ended = outcomeTopic(row.name, row.outcomes);
                // Its numbers came with the counts; its topics are on the
                // way and take their place when the full read lands.
                const pending = topicsPending(row, partial);
                return (
                  <TableRow
                    key={row.project_id}
                    hover
                    tabIndex={0}
                    aria-label={`Open Topics for ${row.name}`}
                    aria-busy={pending || undefined}
                    onClick={() => open(row.project_id, row.name)}
                    onKeyDown={(event) => {
                      if (event.key === "Enter") open(row.project_id, row.name);
                    }}
                    sx={{ height: ROW_HEIGHT.default, cursor: "pointer" }}
                  >
                    <TableCell>
                      <Typography
                        variant="s1"
                        component="div"
                        sx={{ fontWeight: 600 }}
                      >
                        {row.name}
                      </Typography>
                      {kindOf(row) && (
                        <Typography
                          variant="s3"
                          component="div"
                          color="text.tertiary"
                        >
                          {kindOf(row)}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell>
                      <Stack direction="row" alignItems="center" gap={1.25}>
                        <Box>
                          <Tooltip arrow describeChild title={weekTip(row)}>
                            <Typography
                              variant="m3"
                              component="div"
                              sx={{ fontWeight: 600 }}
                            >
                              {row.sessions == null
                                ? "–"
                                : compactCount(row.sessions)}
                            </Typography>
                          </Tooltip>
                          <Typography
                            variant="s3"
                            component="div"
                            color="text.tertiary"
                          >
                            {changeText(row.sessions, row.previous_sessions, {
                              filtered: filters?.length > 0,
                            })}
                          </Typography>
                        </Box>
                        {(row.daily ?? []).length > 0 && (
                          <Box sx={{ width: 70 }}>
                            <DailyBars
                              values={row.daily}
                              height={26}
                              highlightFrom={row.daily.length - 1}
                              label={`${row.unit_label?.many ?? "sessions"} a day this week`}
                            />
                          </Box>
                        )}
                      </Stack>
                    </TableCell>
                    <TableCell sx={{ minWidth: 180 }}>
                      {ended ? (
                        <OutcomeBar
                          topic={ended}
                          max={ended.sessions}
                          soft
                          units={row.unit_label}
                        />
                      ) : (
                        "–"
                      )}
                    </TableCell>
                    <TableCell>
                      <Stack direction="row" alignItems="center" gap={0.75}>
                        <Tooltip arrow title={row.measure?.label ?? ""}>
                          <Typography variant="m3" sx={{ fontWeight: 600 }}>
                            {measureText(row.measure?.value)}
                          </Typography>
                        </Tooltip>
                        {row.measure && (
                          <DeltaChip
                            delta={row.measure.delta}
                            good={row.measure.delta > 0}
                            muted={!row.measure.significant}
                          />
                        )}
                      </Stack>
                    </TableCell>
                    <TableCell sx={{ maxWidth: 320 }}>
                      <WorthALook row={row} pending={pending} />
                    </TableCell>
                    <TableCell align="right">
                      <NewTopics row={row} pending={pending} />
                    </TableCell>
                  </TableRow>
                );
              })}
            </TableBody>
          </Table>
        </Box>
      </Box>

      {partial && held?.shared > 0 && !data?.shared_topics?.length && (
        <HeldSection
          id="org-shared"
          label="Shared across agents"
          rows={Math.min(held.shared, SHARED_GROUPS)}
          rowHeight={88}
        />
      )}
      {(data?.shared_topics ?? []).length > 0 && (
        <Box component="section" aria-labelledby="org-shared">
          <Stack direction="row" alignItems="center" sx={{ mb: 1.5 }}>
            <Typography id="org-shared" component="h2" sx={title}>
              Shared across agents
            </Typography>
            <Box sx={{ flex: 1 }} />
            <OutcomeLegend topics={sharedParts} soft live />
          </Stack>
          <Typography variant="s1" color="text.secondary" sx={{ mb: 1.5 }}>
            Topics that show up in more than one agent
          </Typography>
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: {
                xs: "1fr",
                md: "repeat(2,minmax(0,1fr))",
              },
              columnGap: 4,
            }}
          >
            {data.shared_topics.map((shared) => (
              <Box
                key={shared.name}
                sx={{ py: 1.5, borderTop: 1, borderColor: "divider" }}
              >
                <Tooltip arrow title={shared.description || ""}>
                  <Typography variant="s1" sx={{ fontWeight: 600, mb: 1 }}>
                    {shared.name}
                  </Typography>
                </Tooltip>
                <Stack gap={0.75}>
                  {shared.per_project.map((part) => {
                    const topic = outcomeTopic(part.name, part.outcomes);
                    return (
                      <ButtonBase
                        key={`${part.project_id}-${part.topic_id}`}
                        aria-label={`Open “${part.name}” in ${part.project_name}`}
                        onClick={() => openTopic(part)}
                        sx={{
                          display: "grid",
                          gridTemplateColumns: "150px minmax(0,1fr) 90px",
                          alignItems: "center",
                          gap: 1.5,
                          textAlign: "left",
                          borderRadius: "4px",
                          "&:hover": { bgcolor: "action.hover" },
                        }}
                      >
                        <Box sx={{ minWidth: 0 }}>
                          <Typography variant="s1" noWrap title={part.name}>
                            {part.project_name}
                          </Typography>
                          {/* The topic's own name, where it differs from
                              the group's ("Cancel appointment"). */}
                          {part.name !== shared.name && (
                            <Typography
                              variant="s3"
                              color="text.tertiary"
                              noWrap
                              component="div"
                            >
                              {part.name}
                            </Typography>
                          )}
                        </Box>
                        {topic ? (
                          <OutcomeBar
                            topic={topic}
                            max={topic.sessions}
                            soft
                            units={part.unit_label}
                          />
                        ) : (
                          <span />
                        )}
                        <Typography
                          variant="s1"
                          color="text.secondary"
                          sx={{ textAlign: "right" }}
                        >
                          {`${compactCount(part.sessions)} · ${formatPercent(part.resolved_rate)}`}
                        </Typography>
                      </ButtonBase>
                    );
                  })}
                </Stack>
              </Box>
            ))}
          </Box>
        </Box>
      )}

      {partial && held?.movers > 0 && !data?.movers?.length && (
        <HeldSection
          id="org-movers"
          label="Biggest movers"
          rows={Math.min(held.movers, MOVERS)}
          rowHeight={30}
        />
      )}
      {(data?.movers ?? []).length > 0 && (
        <Box component="section" aria-labelledby="org-movers">
          {/* describeChild: the heading keeps its own name, Biggest
              movers; the sentence describes it. */}
          <Tooltip
            arrow
            describeChild
            placement="top-start"
            title="Across all agents, ranked by how much each topic moved, giving more weight to big topics. Hand-offs to a person are expected, so they are not ranked."
          >
            <Typography
              id="org-movers"
              component="h2"
              sx={{ ...title, mb: 1.5, alignSelf: "flex-start" }}
            >
              Biggest movers
            </Typography>
          </Tooltip>
          <Stack
            sx={{ border: 1, borderColor: "divider", borderRadius: "8px" }}
          >
            {data.movers.map((mover, i) => (
              <ButtonBase
                key={`${mover.project_id}-${mover.topic_id}`}
                aria-label={`Open “${mover.name}” in ${mover.project_name}`}
                onClick={() => openTopic(mover)}
                sx={{
                  display: "grid",
                  gridTemplateColumns:
                    "28px minmax(160px,1.4fr) 130px 130px 120px 90px",
                  alignItems: "center",
                  gap: 2,
                  px: 2,
                  py: 1.25,
                  textAlign: "left",
                  borderTop: i ? 1 : 0,
                  borderColor: "divider",
                  "&:hover": { bgcolor: "action.hover" },
                }}
              >
                <Box
                  aria-hidden="true"
                  sx={{
                    width: 24,
                    height: 24,
                    borderRadius: "50%",
                    bgcolor: "action.selected",
                    display: "inline-flex",
                    alignItems: "center",
                    justifyContent: "center",
                    typography: "s1",
                    fontWeight: 600,
                  }}
                >
                  {i + 1}
                </Box>
                <Tooltip
                  arrow
                  title={`${mover.lens_name} · ${formatCount(mover.sessions)} ${mover.unit_label?.many ?? "sessions"}`}
                >
                  <Typography variant="s1" noWrap sx={{ fontWeight: 500 }}>
                    {mover.name}
                  </Typography>
                </Tooltip>
                <Box>
                  <Chip
                    size="small"
                    variant="outlined"
                    label={mover.project_name}
                  />
                </Box>
                <Typography
                  variant="s1"
                  color="text.secondary"
                  sx={{ textAlign: "right" }}
                  title={mover.measure_label}
                >
                  {`${measureText(mover.from)} → ${measureText(mover.to)}`}
                </Typography>
                <Spark
                  values={mover.sparkline ?? []}
                  tone={mover.improved ? "good" : "bad"}
                />
                <Box sx={{ textAlign: "right" }}>
                  <DeltaChip
                    delta={mover.delta}
                    good={mover.improved}
                    label={pointsText(mover.delta)}
                  />
                </Box>
              </ButtonBase>
            ))}
          </Stack>
        </Box>
      )}
    </Stack>
  );
}

OrgOverview.propTypes = {
  // The All projects read (E21): projects, total, shared_topics, movers.
  data: PropTypes.object,
  // The window that read covers ({start, end}); topic links carry it.
  range: PropTypes.shape({ start: PropTypes.string, end: PropTypes.string }),
  // Project id -> its kind ("chat", "agent", "voice"), from the project list.
  kinds: PropTypes.instanceOf(Map),
  // Whether All projects' filters narrow the read.
  filtered: PropTypes.bool,
  // Whether the filtered read is still on its way (the last read's rows
  // are shown meanwhile).
  counting: PropTypes.bool,
  // Whether `data` is the counts read: every row's numbers, its topics
  // (Worth a look, New topics) still on their way.
  partial: PropTypes.bool,
  // While partial, how many shared topics and movers the last read showed:
  // their places are held until the full read lands.
  held: PropTypes.shape({
    shared: PropTypes.number,
    movers: PropTypes.number,
  }),
  // Those filters as the read sends them; a dashboard widget keeps them.
  filters: PropTypes.array,
  // The applied filters' chips, shown above the projects.
  chips: PropTypes.node,
};
