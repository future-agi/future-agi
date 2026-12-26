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
import { SMALL_CHANGE } from "src/sections/topics/explore/exploreModel";
import { compactCount } from "src/sections/topics/explore/live/liveModel";
import { DailyBars } from "src/sections/topics/explore/live/customize/customizeParts";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import AddToDashboardButton from "./AddToDashboardButton";
import { rememberProject } from "./hubContext";
import { HUB_TABS, hubPath, projectKindLabel } from "./insightsHubLinks";
import {
  changeText,
  measureText,
  moverAsShown,
  orgTopicPath,
  outcomeTopic,
  pointsText,
  readShare,
  topicsPending,
} from "./orgOverviewModel";

// Insights › Topics with the project picker on "All projects": every
// project with what Topics found in it this week, the topics several
// agents share, and the biggest movers across them. Clicking a project
// opens its Topics; clicking a topic opens it in its project.

const title = { typography: "m3", fontWeight: 600 };
// A mover's six columns need this much of the list's own width. In a
// narrower one its project and numbers go under its name, without the line.
const MOVERS_WIDE = "@container (min-width: 760px)";

// "183,123 sessions this week · 171,557 last week", in the project's unit.
function weekTip(row) {
  if (row.sessions == null) return "";
  const many = row.unit_label?.many ?? "sessions";
  const now = `${formatCount(row.sessions)} ${many} this week`;
  if (row.previous_sessions == null) return now;
  return `${now} · ${formatCount(row.previous_sessions)} last week`;
}

// A topic's change is called one from this many points, a whole project's from
// one: a muted change of fewer may be real, and is only small.
const TOPIC_POINTS = 0.05;
const PROJECT_POINTS = 0.01;

// A change of a point or more; one the data can't tell from noise is drawn
// muted and with no arrow rather than hidden.
function DeltaChip({ delta, good, muted = false, least = PROJECT_POINTS }) {
  if (!Number.isFinite(delta) || Math.round(delta * 100) === 0) return null;
  let color = good ? "status.success.solid" : "status.danger.solid";
  if (muted) color = "text.secondary";
  const chip = (
    <Chip
      size="small"
      label={pointsText(delta, !muted)}
      sx={{ color, bgcolor: "action.hover" }}
    />
  );
  if (!muted) return chip;
  const why =
    Math.abs(delta) < least - 1e-9
      ? SMALL_CHANGE
      : "Within this project's normal ups and downs";
  return (
    <Tooltip arrow title={why}>
      {chip}
    </Tooltip>
  );
}
DeltaChip.propTypes = {
  delta: PropTypes.number,
  good: PropTypes.bool,
  muted: PropTypes.bool,
  least: PropTypes.number,
};

// A mover's colour: none for one that can't be told from noise.
const moverTone = ({ significant, improved }) =>
  significant === false ? "quiet" : improved ? "good" : "bad";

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
  const { success, danger, neutral } = theme.palette.status;
  const color = { good: success, bad: danger }[tone]?.solid ?? neutral.solid;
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

// A cell whose words are still being read: a line of text's place, in the
// type (`variant`) the words take, so the row keeps its height and nothing
// moves when they land.
function PendingText({
  width,
  variant = "s1",
  block = false,
  testId = "org-topics-pending",
}) {
  return (
    <Skeleton
      variant="text"
      width={width}
      sx={{ typography: variant, display: block ? "block" : "inline-block" }}
      data-testid={testId}
    />
  );
}
PendingText.propTypes = {
  width: PropTypes.oneOfType([PropTypes.number, PropTypes.string]).isRequired,
  variant: PropTypes.string,
  block: PropTypes.bool,
  testId: PropTypes.string,
};

// A row's numbers while the filters' counts are read: none of the last
// read's numbers stay on screen under the new filters' chips.
const pendingNumber = (width, variant = "m3") => (
  <PendingText
    width={width}
    variant={variant}
    block
    testId="org-numbers-pending"
  />
);

// Shared across agents' layout, the same for its groups and for the
// outline that holds their places.
const SHARED_GRID = {
  display: "grid",
  gridTemplateColumns: { xs: "1fr", md: "repeat(2,minmax(0,1fr))" },
  columnGap: 4,
};
const SHARED_GROUP = { py: 1.5, borderTop: 1, borderColor: "divider" };
const SHARED_PART = {
  display: "grid",
  gridTemplateColumns: "150px minmax(0,1fr) 90px",
  alignItems: "center",
  gap: 1.5,
};
const SHARED_TITLE = { fontWeight: 600, mb: 1 };

// A line's place inside the very element its words take, so the outline
// keeps that element's height.
const heldLine = (width) => (
  <Skeleton variant="text" width={width} sx={{ display: "inline-block" }} />
);

// Shared across agents' heading with its outcome key (`legend`), and the
// line under it.
function SharedHeading({ legend }) {
  return (
    <>
      <Stack direction="row" alignItems="center" sx={{ mb: 1.5 }}>
        <Typography id="org-shared" component="h2" sx={title}>
          Shared across agents
        </Typography>
        <Box sx={{ flex: 1 }} />
        {legend}
      </Stack>
      <Typography variant="s1" color="text.secondary" sx={{ mb: 1.5 }}>
        Topics that show up in more than one agent
      </Typography>
    </>
  );
}
SharedHeading.propTypes = { legend: PropTypes.node };

// Shared across agents while its topics are read: the last read's groups
// as outlines in the section's own grid, each part a line (two where it
// named its own topic), so nothing below moves when the groups land.
function HeldShared({ groups }) {
  return (
    <Box component="section" aria-labelledby="org-shared" aria-busy="true">
      <SharedHeading
        legend={
          <Skeleton
            variant="text"
            width={220}
            sx={{ typography: "caption", my: 0.25 }}
          />
        }
      />
      <Box sx={SHARED_GRID} data-testid="org-shared-held">
        {groups.map((parts, g) => (
          <Box key={g} sx={SHARED_GROUP} data-testid="org-shared-held-group">
            <Typography variant="s1" sx={SHARED_TITLE}>
              {heldLine(180)}
            </Typography>
            <Stack gap={0.75}>
              {parts.map((named, i) => (
                <Box
                  key={i}
                  sx={SHARED_PART}
                  data-testid="org-shared-held-part"
                >
                  <Box sx={{ minWidth: 0 }}>
                    <Typography variant="s1" noWrap>
                      {heldLine(110)}
                    </Typography>
                    {named && (
                      <Typography variant="s3" noWrap component="div">
                        {heldLine(90)}
                      </Typography>
                    )}
                  </Box>
                  <Skeleton variant="rounded" height={10} />
                  <Typography variant="s1" sx={{ textAlign: "right" }}>
                    {heldLine(60)}
                  </Typography>
                </Box>
              ))}
            </Stack>
          </Box>
        ))}
      </Box>
    </Box>
  );
}
HeldShared.propTypes = {
  groups: PropTypes.arrayOf(PropTypes.arrayOf(PropTypes.bool)).isRequired,
};

// Biggest movers while they are read: the section's heading and bordered
// list, a row's place (the 30px sparkline sets a row's height) for each
// mover the last read showed.
function HeldMovers({ rows }) {
  return (
    <Box component="section" aria-labelledby="org-movers" aria-busy="true">
      <Typography id="org-movers" component="h2" sx={{ ...title, mb: 1.5 }}>
        Biggest movers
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
            <Skeleton variant="rounded" height={30} />
          </Box>
        ))}
      </Stack>
    </Box>
  );
}
HeldMovers.propTypes = { rows: PropTypes.number.isRequired };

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

// A project's numbers: this week (and its change and bars), how its
// conversations ended and its main measure. `filtered`: the change is the
// filters' share of the week before.
function RowNumbers({ row, filtered }) {
  const ended = outcomeTopic(row.name, row.outcomes);
  return (
    <>
      <TableCell>
        <Stack direction="row" alignItems="center" gap={1.25}>
          <Box>
            <Tooltip arrow describeChild title={weekTip(row)}>
              <Typography variant="m3" component="div" sx={{ fontWeight: 600 }}>
                {row.sessions == null ? "–" : compactCount(row.sessions)}
              </Typography>
            </Tooltip>
            <Typography variant="s3" component="div" color="text.tertiary">
              {changeText(row.sessions, row.previous_sessions, { filtered })}
            </Typography>
            {readShare(row) && (
              <Typography variant="s3" component="div" color="text.tertiary">
                {readShare(row)}
              </Typography>
            )}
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
    </>
  );
}
RowNumbers.propTypes = {
  row: PropTypes.object.isRequired,
  filtered: PropTypes.bool,
};

// The same cells while the filters' counts are read: each number's place,
// in the type it takes.
function PendingNumbers() {
  return (
    <>
      <TableCell>
        <Stack direction="row" alignItems="center" gap={1.25}>
          <Box>
            {pendingNumber(48)}
            {pendingNumber(96, "s3")}
          </Box>
          <Skeleton variant="rounded" width={70} height={26} />
        </Stack>
      </TableCell>
      <TableCell sx={{ minWidth: 180 }}>
        <Skeleton variant="rounded" height={10} />
      </TableCell>
      <TableCell>{pendingNumber(40)}</TableCell>
    </>
  );
}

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
  // read's: none of their numbers is the filters', so none is printed,
  // only each project's place.
  const waiting = filtered && counting;
  let counted = `${compactCount(total)} this week`;
  if (waiting) counted = "Counting…";
  else if (Number.isFinite(matched))
    counted = `${compactCount(matched)} of ${compactCount(total)} this week`;
  // Until the full read is in, the shared topics and the movers are the
  // last read's (or none, in the counts): their places are held instead.
  const holding = waiting || partial;
  const sharedTopics = holding ? [] : data?.shared_topics ?? [];
  const movers = holding ? [] : (data?.movers ?? []).map(moverAsShown);
  // Every shared topic's part, for the outcome key beside the section.
  const sharedParts = sharedTopics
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
                // Its numbers came with the counts; its topics are on the
                // way and take their place when the full read lands. While
                // counting, the numbers are on their way too.
                const pending = waiting || topicsPending(row, partial);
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
                    {waiting ? (
                      <PendingNumbers />
                    ) : (
                      <RowNumbers row={row} filtered={filters?.length > 0} />
                    )}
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

      {holding && held?.shared?.length > 0 && (
        <HeldShared groups={held.shared} />
      )}
      {sharedTopics.length > 0 && (
        <Box component="section" aria-labelledby="org-shared">
          <SharedHeading
            legend={<OutcomeLegend topics={sharedParts} soft live />}
          />
          <Box sx={SHARED_GRID}>
            {sharedTopics.map((shared) => (
              <Box key={shared.name} sx={SHARED_GROUP}>
                <Tooltip arrow title={shared.description || ""}>
                  <Typography variant="s1" sx={SHARED_TITLE}>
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
                          ...SHARED_PART,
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

      {holding && held?.movers > 0 && <HeldMovers rows={held.movers} />}
      {movers.length > 0 && (
        <Box
          component="section"
          aria-labelledby="org-movers"
          sx={{ containerType: "inline-size" }}
        >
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
          {/* The server's floor (org_overview.py MOVER_MIN_UNITS). */}
          <Typography
            variant="s2"
            component="p"
            color="text.secondary"
            sx={{ mt: -1, mb: 1.5 }}
          >
            Topics with 300 or more sessions, runs or calls this week
          </Typography>
          <Stack
            sx={{ border: 1, borderColor: "divider", borderRadius: "8px" }}
          >
            {movers.map((mover, i) => (
              <ButtonBase
                key={`${mover.project_id}-${mover.topic_id}`}
                aria-label={`Open “${mover.name}” in ${mover.project_name}`}
                onClick={() => openTopic(mover)}
                sx={{
                  display: "grid",
                  gridTemplateColumns: "28px minmax(0, 1fr) auto",
                  alignItems: "center",
                  columnGap: 1.5,
                  rowGap: 0.75,
                  [MOVERS_WIDE]: {
                    gridTemplateColumns:
                      "28px minmax(160px, 1.4fr) 130px 130px 120px 90px",
                    gap: 2,
                  },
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
                  <Typography
                    variant="s1"
                    sx={{
                      fontWeight: 500,
                      minWidth: 0,
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                      [MOVERS_WIDE]: { whiteSpace: "nowrap" },
                    }}
                  >
                    {mover.name}
                  </Typography>
                </Tooltip>
                <Box
                  sx={{
                    minWidth: 0,
                    gridRow: 2,
                    gridColumn: 2,
                    [MOVERS_WIDE]: { gridRow: "auto", gridColumn: "auto" },
                  }}
                >
                  <Chip
                    size="small"
                    variant="outlined"
                    label={mover.project_name}
                    sx={{ maxWidth: "100%" }}
                  />
                </Box>
                <Typography
                  variant="s1"
                  color="text.secondary"
                  sx={{
                    textAlign: "right",
                    gridRow: 2,
                    gridColumn: 3,
                    [MOVERS_WIDE]: { gridRow: "auto", gridColumn: "auto" },
                  }}
                  title={mover.measure_label}
                >
                  {`${measureText(mover.from)} → ${measureText(mover.to)}`}
                </Typography>
                <Box
                  sx={{
                    display: "none",
                    [MOVERS_WIDE]: { display: "block" },
                  }}
                >
                  <Spark
                    values={mover.sparkline ?? []}
                    tone={moverTone(mover)}
                  />
                </Box>
                <Box
                  sx={{
                    textAlign: "right",
                    gridRow: 1,
                    gridColumn: 3,
                    [MOVERS_WIDE]: { gridRow: "auto", gridColumn: "auto" },
                  }}
                >
                  <DeltaChip
                    delta={mover.delta}
                    good={mover.improved}
                    muted={mover.significant === false}
                    least={TOPIC_POINTS}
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
  // Whether the filtered read is still on its way (the last read's
  // projects are shown meanwhile, none of their numbers).
  counting: PropTypes.bool,
  // Whether `data` is the counts read: every row's numbers, its topics
  // (Worth a look, New topics) still on their way.
  partial: PropTypes.bool,
  // While counting or partial, the places the last read's shared topics
  // (each group's parts: whether each has a second line) and movers (how
  // many) took: held until the full read lands (`heldPlaces`).
  held: PropTypes.shape({
    shared: PropTypes.arrayOf(PropTypes.arrayOf(PropTypes.bool)),
    movers: PropTypes.number,
  }),
  // Those filters as the read sends them; a dashboard widget keeps them.
  filters: PropTypes.array,
  // The applied filters' chips, shown above the projects.
  chips: PropTypes.node,
};
