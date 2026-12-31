import PropTypes from "prop-types";
import { Fragment, forwardRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { format } from "date-fns";
import {
  Box,
  Checkbox,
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
  TableSortLabel,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { fDateTime } from "src/utils/format-time";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import RlHeldOutCell from "src/sections/simulate/environments/workspace/rl/RlHeldOutCell";
import {
  RlPickCell,
  RlRunStatus,
} from "src/sections/simulate/environments/workspace/rl/RlRunsTable";
import { neutralCheckboxSx } from "src/sections/simulate/environments/workspace/runs/detail/trace/traceTable.constants";
import {
  NUM_SX,
  RL_RUNS_COPY,
  LAST_ROW_OPEN,
  RL_TABLE_SX,
  pct,
  runDetail,
  runTitle,
} from "src/sections/simulate/environments/workspace/rl/rl.constants";
import {
  RL_TRAINING_COLUMNS,
  RL_TRAINING_COPY,
  lockText,
  groupPath,
  navigationOf,
  readyPath,
  runPath,
  sortDirectionOf,
} from "./rlTraining.constants";
import RlRunMenu from "./RlRunMenu";
import {
  canDelete,
  isPicked,
  pagePicksOf,
  pickBlock,
  pickOf,
} from "./runPicks";

const COLS = RL_TRAINING_COLUMNS.length + 2;
const VIEWER_SETUP_LOCK = "You don't have permission to set up RL training.";
const [RUN_COLUMN, TRAINS_ON_COLUMN] = RL_TRAINING_COLUMNS;
const CHECKBOX_WIDTH = 24;
const MENU_BUTTON_WIDTH = 24;
const HEAD_HEIGHT = 32;
const FRAME_SX = {
  minHeight: 0,
  overflow: "auto",
  scrollPaddingTop: HEAD_HEIGHT,
};
const PICK_CELL_SX = { width: CHECKBOX_WIDTH };
const MENU_CELL_SX = { width: MENU_BUTTON_WIDTH, textAlign: "right" };
const DASH = (
  <Box component="span" sx={{ color: "text.tertiary" }}>
    —
  </Box>
);
// Lets a colSpan cell's text ellipsize instead of widening the table.
const FIT = { width: 0, minWidth: "100%" };
const bar = { bgcolor: "divider" };
const ROW_SX = {
  cursor: "pointer",
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "primary.main",
    outlineOffset: -2,
  },
};

function TickSkeleton() {
  return (
    <Skeleton
      variant="rounded"
      width={18}
      height={18}
      sx={{ ...bar, m: "3px", borderRadius: "4px" }}
    />
  );
}

function Head({ loading = false, pagePick, sort, onSort }) {
  return (
    <TableHead>
      <TableRow>
        <TableCell padding="checkbox" sx={PICK_CELL_SX}>
          {pagePick ? (
            <Checkbox
              size="small"
              checked={pagePick.checked}
              indeterminate={pagePick.some && !pagePick.checked}
              disabled={pagePick.disabled}
              onChange={() => pagePick.onChange(!pagePick.checked)}
              inputProps={{ "aria-label": RL_TRAINING_COPY.selectPage }}
              sx={{ p: 0.5, ...neutralCheckboxSx }}
            />
          ) : (
            <Box sx={{ width: CHECKBOX_WIDTH }}>
              {loading && <TickSkeleton />}
            </Box>
          )}
        </TableCell>
        {RL_TRAINING_COLUMNS.map(({ label, sortKey, tip, sx }) => {
          const direction = Boolean(sort) && sortDirectionOf(sort, sortKey);
          const heading =
            sort && sortKey ? (
              <TableSortLabel
                active={Boolean(direction)}
                direction={direction || (sortKey === "name" ? "asc" : "desc")}
                disabled={!onSort}
                onClick={() => onSort(sortKey)}
                sx={sx.textAlign && { flexDirection: "row-reverse" }}
              >
                {label}
              </TableSortLabel>
            ) : (
              <Box component="span">{label}</Box>
            );
          return (
            <TableCell key={label} sx={sx} sortDirection={direction}>
              {tip ? (
                <Tooltip describeChild arrow title={tip}>
                  {heading}
                </Tooltip>
              ) : (
                heading
              )}
            </TableCell>
          );
        })}
        <TableCell sx={MENU_CELL_SX}>
          <Box sx={{ width: MENU_BUTTON_WIDTH }} />
        </TableCell>
      </TableRow>
    </TableHead>
  );
}
Head.propTypes = {
  loading: PropTypes.bool,
  pagePick: PropTypes.shape({
    checked: PropTypes.bool.isRequired,
    some: PropTypes.bool.isRequired,
    disabled: PropTypes.bool.isRequired,
    onChange: PropTypes.func.isRequired,
  }),
  sort: PropTypes.string,
  onSort: PropTypes.func,
};

function GroupRow({ group, open, onToggle, onSetup, canEdit = true }) {
  const {
    environmentId,
    suiteReleaseId,
    isReady,
    environmentName,
    runs,
    runCount,
  } = group;
  const href = isReady
    ? readyPath(suiteReleaseId)
    : canEdit || runs.length > 0
      ? groupPath(environmentId, runs.length > 0)
      : paths.dashboard.simulate.environments.workspaceTab(
          environmentId,
          "overview",
        );
  return (
    <TableRow
      data-testid={`rl-group-${environmentId}`}
      aria-expanded={open}
      onClick={(event) => {
        if (event.target.closest("[data-rl-setup-slot]")) return;
        onToggle();
      }}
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
          {runCount > 0 && (
            <Typography
              component="span"
              sx={{
                typography: "s3",
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
                flexShrink: 0,
              }}
            >
              {`· ${RL_TRAINING_COPY.runCount(runCount)}`}
            </Typography>
          )}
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
          <Box
            data-rl-setup-slot=""
            sx={{ display: "flex", pl: 2, "&&": { ml: "auto" } }}
          >
            <ViewerLock locked={!canEdit} title={VIEWER_SETUP_LOCK}>
              <Box
                component="button"
                type="button"
                disabled={!canEdit}
                aria-label={RL_TRAINING_COPY.setupOn(environmentName)}
                onClick={(event) => {
                  event.stopPropagation();
                  if (!canEdit) return;
                  onSetup(group);
                }}
                sx={{
                  border: 0,
                  p: 0,
                  background: "none",
                  cursor: canEdit ? "pointer" : "not-allowed",
                  font: "inherit",
                  typography: "s3",
                  fontWeight: "fontWeightMedium",
                  color: canEdit ? "text.secondary" : "text.disabled",
                  textDecoration: "underline",
                  flexShrink: 0,
                }}
              >
                {RL_TRAINING_COPY.setup}
              </Box>
            </ViewerLock>
          </Box>
        </Stack>
      </TableCell>
    </TableRow>
  );
}
GroupRow.propTypes = {
  group: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onToggle: PropTypes.func.isRequired,
  onSetup: PropTypes.func.isRequired,
  canEdit: PropTypes.bool,
};

// The row a group without runs keeps: its active lock. Refs and the rest go to the row,
// for the fold's Fade.
const NextStepRow = forwardRef(function NextStepRow(
  { group, canEdit = true, ...fade },
  ref,
) {
  const navigate = useNavigate();
  const path = canEdit
    ? groupPath(group.environmentId, false)
    : paths.dashboard.simulate.environments.workspaceTab(
        group.environmentId,
        "overview",
      );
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
      sx={ROW_SX}
    >
      <TableCell />
      <TableCell colSpan={COLS - 1}>
        <OverflowTooltip title={lead}>
          <Typography
            noWrap
            sx={{ typography: "s2", color: "text.tertiary", ...FIT }}
          >
            {lead}
          </Typography>
        </OverflowTooltip>
      </TableCell>
    </TableRow>
  );
});
NextStepRow.propTypes = {
  group: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
};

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

const RunRow = forwardRef(function RunRow(
  { run, group, selection, onPick, onMenu, ...fade },
  ref,
) {
  const navigate = useNavigate();
  const path = runPath(group, run.id);
  const navOpts = navigationOf(group);
  const picked = isPicked(selection, run);
  const name = runTitle(run);
  // As in Training runs: untagged attempts say how to get a curve, not what they train.
  const detail = runDetail(run);
  // A run with no attempt yet has trained on no lock.
  const lock = run.lock && lockText(run.lock);
  return (
    <TableRow
      {...fade}
      ref={ref}
      hover
      selected={picked}
      tabIndex={0}
      aria-label={RL_RUNS_COPY.openRun(name)}
      onClick={() => navigate(path, navOpts)}
      onKeyDown={(event) => event.key === "Enter" && navigate(path, navOpts)}
      sx={ROW_SX}
    >
      <RlPickCell
        name={name}
        checked={picked}
        why={pickBlock(run, selection)}
        onToggle={() => onPick([pickOf(run, group)], !picked)}
      />
      <TableCell sx={RUN_COLUMN.sx}>
        <OverflowTooltip title={detail ? `${name} · ${detail}` : name}>
          <Typography noWrap sx={{ typography: "s2", minWidth: 0 }}>
            <Box
              component="span"
              sx={{ color: "text.primary", fontWeight: "fontWeightMedium" }}
            >
              {name}
            </Box>
            {detail && (
              <Box
                component="span"
                sx={{ typography: "s3", color: "text.tertiary", ml: 0.75 }}
              >
                {detail}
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
      <TableCell
        sx={MENU_CELL_SX}
        onClick={(event) => event.stopPropagation()}
        onKeyDown={(event) => event.stopPropagation()}
      >
        <IconButton
          size="small"
          aria-label={RL_TRAINING_COPY.actionsFor(name)}
          aria-haspopup="menu"
          onClick={(event) => onMenu(run, group, event.currentTarget)}
          sx={{ p: 0.5, color: "text.secondary" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
      </TableCell>
    </TableRow>
  );
});
RunRow.propTypes = {
  run: PropTypes.object.isRequired,
  group: PropTypes.object.isRequired,
  selection: PropTypes.object.isRequired,
  onPick: PropTypes.func.isRequired,
  onMenu: PropTypes.func.isRequired,
};

// Two groups' worth of rows: a header and four runs, then a header and three.
const SKELETON_GROUPS = [4, 3];
const BAR_WIDTHS = [null, 96, 40, 32, 72, 88, 56];

export function RlTrainingTableSkeleton({ sort }) {
  return (
    <Box aria-busy="true" data-testid="rl-training-skeleton" sx={FRAME_SX}>
      <Table stickyHeader size="small" sx={RL_TABLE_SX}>
        <Head loading sort={sort} />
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
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        "&&": { ml: "auto" },
                      }}
                    >
                      {RL_TRAINING_COPY.setup}
                    </Typography>
                  </Stack>
                </TableCell>
              </TableRow>
              {Array.from({ length: rows }, (_, row) => (
                // eslint-disable-next-line react/no-array-index-key
                <TableRow key={row}>
                  <TableCell padding="checkbox">
                    <TickSkeleton />
                  </TableCell>
                  {RL_TRAINING_COLUMNS.map(({ label, sx }, column) => (
                    <TableCell key={label} sx={sx}>
                      <Skeleton
                        variant="text"
                        width={BAR_WIDTHS[column] ?? "40%"}
                        sx={{
                          ...bar,
                          ...(sx.textAlign && { ml: "auto" }),
                        }}
                      />
                    </TableCell>
                  ))}
                  <TableCell>
                    <Skeleton
                      variant="rounded"
                      width={16}
                      height={4}
                      sx={{ ...bar, ml: "auto", mr: 0.5 }}
                    />
                  </TableCell>
                </TableRow>
              ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
    </Box>
  );
}
RlTrainingTableSkeleton.propTypes = { sort: PropTypes.string };

// Every training run on the page, under its environment. Groups start open; a fold
// fades its rows out.
export default function RlTrainingTable({
  frameRef,
  groups,
  paged = false,
  managed = false,
  canEdit: canEditProp,
  selection,
  onPick,
  sort,
  onSort,
  onSetup,
  onDelete,
}) {
  const { canEdit: defaultCanEdit } = useSimulationAccess();
  const canEdit = canEditProp ?? defaultCanEdit;
  const [menu, setMenu] = useState({ open: false });
  const openMenu = (run, group, anchorEl) =>
    setMenu({ open: true, run, group, anchorEl });
  const onPage = pagePicksOf(groups).filter(
    (one) => !selection.all || canDelete(one),
  );
  const pickedOnPage = onPage.filter((one) => isPicked(selection, one));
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
    <Box ref={frameRef} data-testid="rl-training-rows" sx={FRAME_SX}>
      <Table
        stickyHeader
        size="small"
        sx={{ ...RL_TABLE_SX, ...(paged && LAST_ROW_OPEN) }}
        aria-label={RL_TRAINING_COPY.title}
      >
        <Head
          pagePick={
            managed
              ? {
                  checked:
                    onPage.length > 0 && pickedOnPage.length === onPage.length,
                  some: pickedOnPage.length > 0,
                  disabled: !onPage.length,
                  onChange: (wanted) => onPick(onPage, wanted),
                }
              : undefined
          }
          sort={managed ? sort : undefined}
          onSort={onSort}
        />
        <TableBody>
          {groups.map((group) => {
            const open = !folded[group.environmentId];
            return (
              <Fragment key={group.environmentId}>
                <GroupRow
                  group={group}
                  open={open}
                  onToggle={() => toggle(group.environmentId)}
                  onSetup={onSetup}
                  canEdit={canEdit}
                />
                {group.runs.length === 0
                  ? fade(
                      open,
                      "next",
                      <NextStepRow group={group} canEdit={canEdit} />,
                    )
                  : group.runs.map((run) =>
                      fade(
                        open,
                        run.id,
                        <RunRow
                          run={run}
                          group={group}
                          selection={selection}
                          onPick={onPick}
                          onMenu={openMenu}
                        />,
                      ),
                    )}
              </Fragment>
            );
          })}
        </TableBody>
      </Table>
      <RlRunMenu
        {...menu}
        managed={managed}
        onDelete={onDelete}
        onClose={() => setMenu((current) => ({ ...current, open: false }))}
      />
    </Box>
  );
}
RlTrainingTable.propTypes = {
  frameRef: PropTypes.shape({ current: PropTypes.object }),
  groups: PropTypes.arrayOf(PropTypes.object).isRequired,
  // The pager's top line stands in for the last row's.
  paged: PropTypes.bool,
  managed: PropTypes.bool,
  canEdit: PropTypes.bool,
  onDelete: PropTypes.func,
  selection: PropTypes.shape({
    all: PropTypes.bool.isRequired,
    picks: PropTypes.arrayOf(PropTypes.object).isRequired,
  }).isRequired,
  onPick: PropTypes.func.isRequired,
  sort: PropTypes.string.isRequired,
  onSort: PropTypes.func.isRequired,
  onSetup: PropTypes.func.isRequired,
};
