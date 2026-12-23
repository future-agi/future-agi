import PropTypes from "prop-types";
import { Fragment, forwardRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { format } from "date-fns";
import {
  Box,
  Fade,
  IconButton,
  Link,
  Skeleton,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { fDateTime } from "src/utils/format-time";
import RlHeldOutCell from "src/sections/simulate/environments/workspace/rl/RlHeldOutCell";
import { RlRunStatus } from "src/sections/simulate/environments/workspace/rl/RlRunsTable";
import {
  NUM_SX,
  RL_RUN_PARAM,
  RL_RUNS_COPY,
  LAST_ROW_OPEN,
  RL_TABLE_SX,
  pct,
  runTitle,
} from "src/sections/simulate/environments/workspace/rl/rl.constants";
import {
  RL_TRAINING_COLUMNS,
  RL_TRAINING_COPY,
  lockText,
  groupPath,
  runPath,
} from "./rlTraining.constants";

const COLS = RL_TRAINING_COLUMNS.length;
const [RUN_COLUMN, TRAINS_ON_COLUMN] = RL_TRAINING_COLUMNS;
// Run names sit under the group's name, past its chevron (on top of the cell's own 12px).
const INDENT = { pl: 3 };
const DASH = (
  <Box component="span" sx={{ color: "text.tertiary" }}>
    —
  </Box>
);
// Lets a colSpan cell's text ellipsize instead of widening the table.
const FIT = { width: 0, minWidth: "100%" };
const bar = { bgcolor: "divider" };

function Head() {
  return (
    <TableHead>
      <TableRow>
        {RL_TRAINING_COLUMNS.map(({ label, tip, sx }) => (
          <TableCell key={label} sx={sx}>
            {tip ? (
              <Tooltip arrow title={tip}>
                <Box component="span">{label}</Box>
              </Tooltip>
            ) : (
              label
            )}
          </TableCell>
        ))}
      </TableRow>
    </TableHead>
  );
}

const readyHref = (suiteId, runId) => {
  const qs = new URLSearchParams({ ready: suiteId });
  if (runId) qs.set(RL_RUN_PARAM, runId);
  return `${paths.dashboard.simulate.rlTraining}?${qs.toString()}`;
};

function GroupRow({ group, open, onToggle }) {
  const { environmentId, suiteReleaseId, isReady, environmentName, runs } =
    group;
  const href = isReady
    ? readyHref(suiteReleaseId)
    : groupPath(environmentId, runs.length > 0);
  return (
    <TableRow
      data-testid={`rl-group-${environmentId}`}
      aria-expanded={open}
      onClick={onToggle}
      sx={{ cursor: "pointer", "&:hover td": { bgcolor: "action.hover" } }}
    >
      <TableCell colSpan={COLS}>
        <Stack direction="row" alignItems="center" spacing={1} sx={FIT}>
          <IconButton
            size="small"
            aria-label={RL_TRAINING_COPY.toggle(open, environmentName)}
            aria-expanded={open}
            onClick={(event) => {
              event.stopPropagation();
              onToggle();
            }}
            sx={{ p: 0.25 }}
          >
            <Iconify
              icon="solar:alt-arrow-down-linear"
              width={11}
              sx={{
                color: "text.tertiary",
                transform: open ? "none" : "rotate(-90deg)",
                transition: (theme) =>
                  theme.transitions.create("transform", {
                    duration: theme.transitions.duration.shorter,
                  }),
              }}
            />
          </IconButton>
          <OverflowTooltip title={environmentName}>
            <Link
              component={RouterLink}
              href={href}
              state={isReady ? { environmentName } : undefined}
              onClick={(event) => event.stopPropagation()}
              underline="hover"
              color="text.primary"
              noWrap
              sx={{
                typography: "s2",
                fontWeight: "fontWeightMedium",
                minWidth: 0,
              }}
            >
              {environmentName}
            </Link>
          </OverflowTooltip>
          {isReady && (
            <Box
              component="span"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                px: 0.75,
                borderRadius: 0.75,
                border: 1,
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              {RL_TRAINING_COPY.readyBadge}
            </Box>
          )}
        </Stack>
      </TableCell>
    </TableRow>
  );
}
GroupRow.propTypes = {
  group: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
};

// The row a group without runs keeps: its active lock. Refs and the rest go to the row,
// for the fold's Fade.
const NextStepRow = forwardRef(function NextStepRow({ group, ...fade }, ref) {
  const navigate = useNavigate();
  const path = groupPath(group.environmentId, false);
  const lead = RL_TRAINING_COPY.noRuns(lockText(group.lock));
  return (
    <TableRow
      {...fade}
      ref={ref}
      hover
      tabIndex={0}
      aria-label={RL_TRAINING_COPY.setupFor(group.environmentName)}
      onClick={() => navigate(path)}
      onKeyDown={(event) => event.key === "Enter" && navigate(path)}
      sx={{ cursor: "pointer" }}
    >
      <TableCell colSpan={COLS}>
        <OverflowTooltip title={lead}>
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.tertiary", ...FIT, ...INDENT }}
          >
            {lead}
          </Typography>
        </OverflowTooltip>
      </TableCell>
    </TableRow>
  );
});
NextStepRow.propTypes = { group: PropTypes.object.isRequired };

function Score({ score }) {
  if (!score || score.rate == null) return DASH;
  return (
    <>
      <Box component="span" sx={{ color: "text.primary" }}>
        {pct(score.rate)}
      </Box>
      <Box
        component="span"
        sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
      >
        {`${score.passed.toLocaleString()}/${score.scored.toLocaleString()}`}
      </Box>
    </>
  );
}
Score.propTypes = { score: PropTypes.object };

const RunRow = forwardRef(function RunRow({ run, group, ...fade }, ref) {
  const navigate = useNavigate();
  const path = group.isReady
    ? readyHref(group.suiteReleaseId, run.id)
    : runPath(group.environmentId, run.id);
  const navOpts = group.isReady
    ? { state: { environmentName: group.environmentName } }
    : undefined;
  const name = runTitle(run);
  // As in Training runs: untagged attempts say how to get a curve, not what they train.
  const kind =
    run.kind === "untagged"
      ? RL_RUNS_COPY.untaggedDetail
      : RL_RUNS_COPY.kinds[run.trains];
  // A run with no attempt yet has trained on no lock.
  const lock = run.lock && lockText(run.lock);
  return (
    <TableRow
      {...fade}
      ref={ref}
      hover
      tabIndex={0}
      aria-label={RL_RUNS_COPY.openRun(name)}
      onClick={() => navigate(path, navOpts)}
      onKeyDown={(event) => event.key === "Enter" && navigate(path, navOpts)}
      sx={{ cursor: "pointer" }}
    >
      <TableCell sx={RUN_COLUMN.sx}>
        <OverflowTooltip title={kind ? `${name} · ${kind}` : name}>
          <Typography noWrap sx={{ typography: "s2", minWidth: 0, ...INDENT }}>
            <Box
              component="span"
              sx={{ color: "text.primary", fontWeight: "fontWeightMedium" }}
            >
              {name}
            </Box>
            {kind && (
              <Box
                component="span"
                sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
              >
                {kind}
              </Box>
            )}
          </Typography>
        </OverflowTooltip>
      </TableCell>
      <TableCell sx={TRAINS_ON_COLUMN.sx}>
        {lock ? (
          <OverflowTooltip title={lock}>
            <Typography noWrap sx={{ typography: "s2" }}>
              {lock}
            </Typography>
          </OverflowTooltip>
        ) : (
          DASH
        )}
      </TableCell>
      <TableCell>
        {run.startedAt ? (
          <Tooltip arrow title={fDateTime(run.startedAt)}>
            <Box component="span">
              {format(new Date(run.startedAt), "MMM d")}
            </Box>
          </Tooltip>
        ) : (
          DASH
        )}
      </TableCell>
      <TableCell sx={NUM_SX}>
        {run.attempts == null ? DASH : run.attempts.toLocaleString()}
      </TableCell>
      <TableCell sx={NUM_SX}>
        <Score score={run.trainingScore} />
      </TableCell>
      <TableCell>
        <RlHeldOutCell run={run} />
      </TableCell>
      <TableCell>
        <RlRunStatus state={run.state} />
      </TableCell>
    </TableRow>
  );
});
RunRow.propTypes = {
  run: PropTypes.object.isRequired,
  group: PropTypes.object.isRequired,
};

// Two groups' worth of rows: a header and four runs, then a header and three.
const SKELETON_GROUPS = [4, 3];
const BAR_WIDTHS = [null, 96, 40, 32, 72, 88, 56];

export function RlTrainingTableSkeleton() {
  return (
    <Box aria-busy="true" data-testid="rl-training-skeleton">
      <Table size="small" sx={RL_TABLE_SX}>
        <Head />
        <TableBody>
          {SKELETON_GROUPS.map((rows, group) => (
            // eslint-disable-next-line react/no-array-index-key
            <Fragment key={group}>
              <TableRow>
                <TableCell colSpan={COLS}>
                  {/* the chevron's box, then the name, where GroupRow puts them */}
                  <Stack direction="row" alignItems="center" spacing={1}>
                    <Box sx={{ p: 0.25, display: "flex" }}>
                      <Skeleton
                        variant="rounded"
                        width={12}
                        height={12}
                        sx={bar}
                      />
                    </Box>
                    <Skeleton variant="text" width={220} sx={bar} />
                  </Stack>
                </TableCell>
              </TableRow>
              {Array.from({ length: rows }, (_, row) => (
                // eslint-disable-next-line react/no-array-index-key
                <TableRow key={row}>
                  {RL_TRAINING_COLUMNS.map(({ label, sx }, column) => (
                    <TableCell key={label} sx={sx}>
                      <Skeleton
                        variant="text"
                        width={BAR_WIDTHS[column] ?? "40%"}
                        sx={{
                          ...bar,
                          ...(sx.textAlign && { ml: "auto" }),
                          ...(column === 0 && { ml: 3 }),
                        }}
                      />
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}

// Every training run on the page, under its environment. Groups start open; a fold
// fades its rows out.
export default function RlTrainingTable({ groups, paged = false }) {
  const [folded, setFolded] = useState({});
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const toggle = (envId) =>
    setFolded((previous) => ({ ...previous, [envId]: !previous[envId] }));
  const fade = (open, key, row) => (
    <Fade
      key={key}
      in={open}
      appear={false}
      timeout={reduceMotion ? 0 : undefined}
      unmountOnExit
    >
      {row}
    </Fade>
  );
  return (
    // Its own scroll frame, so a narrow window never scrolls the page sideways.
    <Box sx={{ overflowX: "auto" }}>
      <Table
        size="small"
        sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
        aria-label={RL_TRAINING_COPY.title}
      >
        <Head />
        <TableBody>
          {groups.map((group) => {
            const open = !folded[group.environmentId];
            return (
              <Fragment key={group.environmentId}>
                <GroupRow
                  group={group}
                  open={open}
                  onToggle={() => toggle(group.environmentId)}
                />
                {group.runs.length === 0
                  ? fade(open, "next", <NextStepRow group={group} />)
                  : group.runs.map((run) =>
                      fade(open, run.id, <RunRow run={run} group={group} />),
                    )}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
    </Box>
  );
}
RlTrainingTable.propTypes = {
  groups: PropTypes.arrayOf(PropTypes.object).isRequired,
  // The pager's top line stands in for the last row's.
  paged: PropTypes.bool,
};
