import React, { useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { NO_DELETE, NO_EDIT } from "./leaderboardAccess";
import {
  Box,
  Button,
  Divider,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  compareLabel,
  experimentRunsOf,
  compareOpeningTab,
  compareUrl,
  withCompareRecords,
  wholeExperiments,
} from "./leaderboardModel";
import { selectionCompare } from "./selectionCompare";
import { canRerunHere, defaultRunsTab } from "src/sections/common/Runs/runKind";
import { canIterate } from "src/sections/experiment-detail/iterate/iterateModel";
import {
  iterateHref,
  taskCompareHref,
} from "src/sections/common/Analysis/analysisLinks";
import { KeyCap } from "src/sections/common/ux/KeyCap";
import {
  knownApart,
  planCompare,
  selectionGroupsLine,
} from "src/sections/experiment-detail/matrix/comparableRuns";
import RunSelectionMore from "src/sections/common/Selection/RunSelectionMore";
import {
  ITERATE_TIP,
  VIEWER_TIP,
} from "src/sections/experiment-detail/iterate/IterateButton";

// the interface contract §9 (M6): edit and run doors read the tab's access gates and tips.

// IT-R4 G2 P3: the `Esc` keycap hides below 1300 px to leave room for actions.
const WideOnly = ({ children }) => (
  <Box
    component="span"
    sx={{
      display: "inline-flex",
      "@media (max-width:1299px)": { display: "none" },
    }}
  >
    {children}
  </Box>
);
WideOnly.propTypes = { children: PropTypes.node };

/**
 * IT-R4 G2 P3: the bar sits above the leaderboard footer (bottom offset =
 * the footer's distance from the window bottom + 8 px), never on it.
 */
function useAboveFooter(setBottom) {
  useLayoutEffect(() => {
    const sync = () => {
      const el = document.querySelector('[data-testid="leaderboard-footer"]');
      if (!el) return setBottom(null);
      const r = el.getBoundingClientRect();
      setBottom(Math.max(16, Math.ceil(window.innerHeight - r.top) + 8));
    };
    sync();
    const footerParent = document.querySelector(
      '[data-testid="leaderboard-footer"]',
    )?.parentElement;
    const observer =
      footerParent && typeof ResizeObserver !== "undefined"
        ? new ResizeObserver(sync)
        : null;
    if (footerParent) observer?.observe(footerParent);
    window.addEventListener("resize", sync);
    // A scroll of the page or of <main> moves the footer without a resize.
    document.addEventListener("scroll", sync, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", sync);
      document.removeEventListener("scroll", sync, true);
    };
  }, [setBottom]);
}

// Shared by the grid, cards and medal help while this bar is mounted.
export const SELECTION_GUTTER_VAR = "--fa-selection-gutter";
const BAR_MARGIN = 8;
const PHONE_GAP = 16;

const mainContent = () =>
  document.getElementById("main-content") ?? document.querySelector("main");

/**
 * Centres the bar on the page content (`<main>`), not the window, so it
 * never covers the left nav; returns `{left, maxWidth}`.
 */
function useMainCentre() {
  const [place, setPlace] = useState(null);
  useLayoutEffect(() => {
    const main = mainContent();
    if (!main) return undefined;
    const sync = () => {
      const r = main.getBoundingClientRect();
      setPlace({ left: r.left + r.width / 2, maxWidth: r.width - 32 });
    };
    sync();
    window.addEventListener("resize", sync);
    const ro =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(sync);
    ro?.observe(main);
    return () => {
      window.removeEventListener("resize", sync);
      ro?.disconnect();
    };
  }, []);
  return place;
}

function useSelectionGutter(ref, footerOffset) {
  const theme = useTheme();
  const phoneQuery = theme.breakpoints.down("sm").replace(/^@media\s*/, "");
  useLayoutEffect(() => {
    const bar = ref.current;
    if (!bar) return undefined;
    const { style } = document.body;
    const compact = window.matchMedia?.(phoneQuery);
    const main = mainContent();
    // Measure the slot containing both the table and its legend, not the grid
    // body whose height changes with the gutter. Cards scroll in main instead.
    const tableSlot = main?.querySelector(
      '[data-testid="lb-loading-slot"]',
    )?.parentElement;
    const sync = () => {
      const rect = bar.getBoundingClientRect();
      let space = rect.height + PHONE_GAP;
      if (!compact?.matches) {
        const bottom = Math.min(
          window.innerHeight,
          main?.getBoundingClientRect().bottom ?? Infinity,
          tableSlot?.getBoundingClientRect().bottom ?? Infinity,
        );
        space =
          Math.max(rect.height, bar.offsetHeight, bottom - rect.top) +
          BAR_MARGIN;
      }
      style.setProperty(SELECTION_GUTTER_VAR, `${Math.ceil(space)}px`);
    };
    sync();
    const observer =
      typeof ResizeObserver === "undefined" ? null : new ResizeObserver(sync);
    observer?.observe(bar, { box: "border-box" });
    if (main) observer?.observe(main);
    if (tableSlot) observer?.observe(tableSlot);
    window.addEventListener("resize", sync);
    // Scrolling moves the table and its legend without resizing anything.
    document.addEventListener("scroll", sync, true);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", sync);
      document.removeEventListener("scroll", sync, true);
      style.removeProperty(SELECTION_GUTTER_VAR);
    };
    // The footer offset can move the bar without resizing it.
  }, [ref, phoneQuery, footerOffset]);
}

const Action = ({
  label,
  icon,
  onClick,
  disabled,
  tip,
  color = "text.primary",
  endIcon,
  buttonRef,
  after,
  variant = "text",
}) => (
  <CustomTooltip show={!!tip} title={tip} placement="bottom" size="small" arrow>
    <span>
      <Button
        ref={buttonRef}
        variant={variant}
        color={variant === "contained" ? "primary" : undefined}
        size="small"
        disabled={disabled}
        onClick={onClick}
        startIcon={icon ? <Iconify icon={icon} width={16} /> : undefined}
        endIcon={endIcon ? <Iconify icon={endIcon} width={16} /> : undefined}
        sx={{
          px: 1.25,
          whiteSpace: "nowrap",
          gap: 0.5,
          ...(variant === "contained" ? {} : { color }),
        }}
      >
        {label}
        {after}
      </Button>
    </span>
  </CustomTooltip>
);

Action.propTypes = {
  label: PropTypes.string,
  icon: PropTypes.string,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
  tip: PropTypes.string,
  color: PropTypes.string,
  endIcon: PropTypes.string,
  buttonRef: PropTypes.any,
  after: PropTypes.node,
  variant: PropTypes.string,
};

// What Compare's hint says for the tab it opens, for one run against the
// baseline and for several runs.
const COMPARE_HINTS = {
  data: {
    one: "This run vs the baseline, row by row, in Data  ·  C",
    many: "The selected runs row by row, in Data  ·  C",
  },
  matrix: {
    one: "Every task vs the baseline run in the Matrix  ·  C",
    many: "Every task, every try, in the Matrix  ·  C",
  },
  summary: {
    one: "This run vs the baseline, in the Summary  ·  C",
    many: "How the selected runs score, in the Summary  ·  C",
  },
};

/**
 * Bulk actions on selected runs (§3.7), in the place and style of the old
 * `{n} selected | Re-Run | Delete | Cancel` bar: Compare runs (1–8),
 * Pairwise review (exactly 2), Pin as baseline (1), Rerun ▾, Delete (whole
 * experiments only), Cancel (Esc).
 */
const SelectionBar = ({
  selected,
  allRuns,
  datasetId,
  baselineId,
  baselineRun,
  pinnedRunId,
  canEdit,
  canRun,
  canDelete,
  tips,
  fromUrl,
  navigate,
  onPin,
  onRerun,
  onDelete,
  onCancel,
  onFilterToSelected,
}) => {
  const rerunRef = useRef(null);
  const barRef = useRef(null);
  const [rerunOpen, setRerunOpen] = useState(false);
  const [aboveFooter, setAboveFooter] = useState(null);
  // On cards, applying the gutter can move the footer in the scroll flow.
  useSelectionGutter(barRef, aboveFooter);
  const place = useMainCentre();
  useAboveFooter(setAboveFooter);
  const n = selected.length;
  const compare = withCompareRecords(
    selectionCompare(selected, {
      baselineId,
      baselineRun,
      pinnedId: pinnedRunId,
      allRuns,
    }),
    baselineRun ? [baselineRun] : allRuns,
  );
  const compareHref = compare.error
    ? null
    : compareUrl(datasetId, { ...compare, from: fromUrl });
  // Row 24 (r5I): the tab Compare opens (the same rule compareUrl uses),
  // so the hint names it.
  const compareTab = compare.error
    ? null
    : compareOpeningTab(
        compare.runIds,
        compare.baselineId,
        compare.runs,
        compare.records,
      );
  const pairwise =
    n !== 2
      ? { error: `Pairwise needs exactly 2 runs · you selected ${n}` }
      : knownApart(selected)
        ? { error: planCompare(selected, compare.baselineId).reason }
        : compare;
  // Explain exclusions or why a row-by-row selection isn't available.
  const compareReason = n >= 2 ? compare.reason : null;
  // Side by side acts on all the selected lanes, not the Compare tab's
  // aligned subset. It takes 2–4 lanes, baseline first.
  const sideIds = compare.linkedIds ?? compare.runIds;
  const sideTip =
    n < 2
      ? "Select 2–4 runs. One run? Its row's ⋯ menu has Compare side by side, against the baseline."
      : n > 4
        ? `Side by side shows up to 4 runs · you selected ${n}`
        : `Step through ${selected.map((r) => r.label).join(", ")} task by task, starting where they differ`;
  const whole = wholeExperiments(selected, allRuns);
  const deleteTip = !canDelete
    ? tips?.delete ?? NO_DELETE
    : whole.partial
      ? "Select all runs of an experiment to delete it"
      : null;
  const single = n === 1 ? selected[0] : null;
  const runOk = canRun ?? canEdit;
  const pinTip = !canEdit
    ? tips?.edit ?? NO_EDIT
    : n !== 1
      ? `Pin as baseline needs exactly 1 run · you selected ${n}`
      : single?.run_id === pinnedRunId
        ? `${single.label} is already the dataset baseline`
        : null;
  const failedCount = selected.filter(
    (r) => (r.progress?.errors ?? 0) > 0 || r.status === "Cancelled",
  ).length;
  // dataset integration FE-0: rows rerun only for runs Future AGI starts itself (not a
  // code, harness, voice or uploaded run); evals re-score on any stored run.
  const rerunnable = selected.filter(canRerunHere);
  const rescorable = selected.filter((r) => r.target_type !== "external");
  // Use the Matrix's comparison terms, without exposing the group digest.
  const group = selected[0]?.comparison_group;
  const sharesGroup =
    n > 1 && group && selected.every((run) => run.comparison_group === group);
  const groupsLine = sharesGroup
    ? "Same dataset version, trial plan and evaluators"
    : selectionGroupsLine(selected);

  // EL#4: floats bottom-centre above the Falcon gutter; the toolbar stays
  // where it was and the grid gets a bottom inset of the bar's height.
  return (
    <Box
      ref={barRef}
      role="toolbar"
      aria-label={`${n} ${n === 1 ? "run" : "runs"} selected`}
      data-testid="selection-bar"
      sx={{
        position: "fixed",
        left: place ? `${place.left}px` : "50%",
        transform: "translateX(-50%)",
        bottom: aboveFooter
          ? `max(${aboveFooter}px, calc(16px + var(--fa-fab-gutter, 0px)))`
          : "calc(16px + var(--fa-fab-gutter, 0px))",
        zIndex: (t) => t.zIndex.appBar + 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        boxShadow: (t) => t.customShadows?.z16 ?? t.shadows[8],
        bgcolor: "background.paper",
        // One line whenever it fits: a left offset alone would cap the
        // shrink-to-fit width (it wrapped to two lines at 1440).
        width: "max-content",
        maxWidth: place ? `${place.maxWidth}px` : "calc(100vw - 32px)",
      }}
    >
      {groupsLine ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="selection-groups"
          aria-live="polite"
          // Wraps inside the bar's width (the actions set it), never widens it.
          sx={{ width: 0, minWidth: "100%", px: 2, pt: 0.75 }}
        >
          {groupsLine}
        </Typography>
      ) : null}
      <Stack
        role="group"
        aria-label="Actions on the selected runs"
        direction="row"
        alignItems="center"
        sx={{
          pl: 2,
          pr: 0.5,
          py: 0.5,
          gap: 0.5,
          // Wrap to the available space instead of clipping actions when
          // the bar's max width is narrower than its max-content width.
          flexWrap: "wrap",
        }}
      >
        <Typography
          typography="s1"
          fontWeight="fontWeightMedium"
          sx={{
            pr: 1.5,
            mr: 0.5,
            borderRight: "1px solid",
            borderColor: "divider",
            whiteSpace: "nowrap",
          }}
        >
          {n} {n === 1 ? "run" : "runs"} selected
        </Typography>
        <Action
          label={n === 1 ? "Compare with baseline" : compareLabel(compare, n)}
          icon="solar:transfer-horizontal-linear"
          color="primary.main"
          variant={compare.error ? "text" : "contained"}
          disabled={!!compare.error}
          tip={
            compare.error ??
            // The hint names the tab Compare really opens: Data, Matrix or
            // Summary (compareOpeningTab, row 24).
            COMPARE_HINTS[compareTab]?.[n === 1 ? "one" : "many"]
          }
          endIcon={null}
          onClick={() => navigate(compareHref)}
          // A phone has no keyboard: the C cap shows on wider windows only.
          after={
            <KeyCap sx={{ "@media (max-width:639.95px)": { display: "none" } }}>
              C
            </KeyCap>
          }
        />
        <Action
          label={`Side by side (${Math.min(Math.max(n, 2), 4) === n ? n : "2–4"})`}
          icon="solar:sidebar-minimalistic-linear"
          disabled={n < 2 || n > 4 || !sideIds.length}
          tip={sideTip}
          onClick={() =>
            navigate(
              taskCompareHref({
                datasetId,
                runIds: sideIds,
                baselineId: compare.baselineId,
                from: fromUrl,
              }),
            )
          }
        />
        <Action
          label="Pairwise review"
          icon="solar:users-group-two-rounded-linear"
          disabled={!!pairwise.error}
          tip={
            pairwise.error ??
            "Review the two runs side by side, one row at a time"
          }
          onClick={() =>
            navigate(
              compareUrl(datasetId, {
                ...pairwise,
                review: "pairwise",
                from: fromUrl,
              }),
            )
          }
        />
        <Action
          label="Pin as baseline"
          icon="solar:pin-linear"
          disabled={!!pinTip}
          tip={pinTip ?? "Every delta on this dataset is measured against it"}
          onClick={() => onPin(single.run_id)}
        />
        {single && canIterate(single) ? (
          <Action
            label="Test a fix…"
            icon="solar:branching-paths-up-linear"
            disabled={!canEdit}
            tip={canEdit ? ITERATE_TIP : VIEWER_TIP}
            onClick={() =>
              navigate(
                iterateHref(
                  // IT-R2 G2 P1: the dock opens over the Matrix when the
                  // experiment holds 3+ runs (its answer), else over Data.
                  `/dashboard/develop/experiment/${single.experiment_id}/${defaultRunsTab(experimentRunsOf(allRuns, single.experiment_id))}`,
                  { runId: single.run_id, scope: "all" },
                ),
              )
            }
          />
        ) : null}
        {rerunnable.length || rescorable.length ? (
          <Action
            label={rerunnable.length ? "Rerun" : "Re-score"}
            icon="solar:refresh-linear"
            endIcon="solar:alt-arrow-down-linear"
            buttonRef={rerunRef}
            disabled={!runOk}
            tip={!runOk ? tips?.run ?? NO_EDIT : undefined}
            onClick={() => setRerunOpen(true)}
          />
        ) : null}
        <Menu
          anchorEl={rerunRef.current}
          open={rerunOpen}
          onClose={() => setRerunOpen(false)}
        >
          {rerunnable.length ? (
            <MenuItem
              sx={{ typography: "s1" }}
              onClick={() => {
                setRerunOpen(false);
                onRerun({ mode: "all", runs: rerunnable });
              }}
            >
              Rerun all rows
            </MenuItem>
          ) : null}
          {rerunnable.length ? (
            <MenuItem
              sx={{ typography: "s1" }}
              disabled={!failedCount}
              onClick={() => {
                setRerunOpen(false);
                onRerun({ mode: "failed", runs: rerunnable });
              }}
            >
              Rerun failed rows{failedCount ? "" : " · none failed"}
            </MenuItem>
          ) : null}
          {rescorable.length ? (
            <MenuItem
              sx={{ typography: "s1" }}
              onClick={() => {
                setRerunOpen(false);
                onRerun({ mode: "rescore", runs: rescorable });
              }}
            >
              Re-score evals
            </MenuItem>
          ) : null}
        </Menu>
        <RunSelectionMore
          runs={selected}
          onFilterToSelected={onFilterToSelected}
        />
        <Action
          label="Delete"
          icon="solar:trash-bin-trash-linear"
          color="error.main"
          disabled={!!deleteTip}
          tip={deleteTip ?? undefined}
          onClick={() =>
            onDelete({
              ids: whole.experimentIds,
              runCount: n,
              name:
                whole.experimentIds.length === 1
                  ? selected[0].experiment_name
                  : undefined,
            })
          }
        />
        <Divider orientation="vertical" flexItem sx={{ mx: 0.5, my: 0.5 }} />
        <Action
          label="Clear"
          tip="Clear the selection  ·  Esc"
          onClick={onCancel}
          after={
            <WideOnly>
              <KeyCap>Esc</KeyCap>
            </WideOnly>
          }
        />
      </Stack>
      {compareReason ? (
        <Typography
          typography="s2"
          color="text.secondary"
          role="status"
          data-testid="selection-compare-reason"
          sx={{
            width: 0,
            minWidth: "100%",
            px: 2,
            pb: 0.75,
            overflowWrap: "anywhere",
          }}
        >
          {compareReason}
        </Typography>
      ) : null}
    </Box>
  );
};

SelectionBar.propTypes = {
  onFilterToSelected: PropTypes.func,
  selected: PropTypes.array.isRequired,
  allRuns: PropTypes.array.isRequired,
  datasetId: PropTypes.string.isRequired,
  baselineId: PropTypes.string,
  baselineRun: PropTypes.object,
  pinnedRunId: PropTypes.string,
  canEdit: PropTypes.bool,
  // the interface contract §9 (M6): run-class doors and the access tips (leaderboardGates).
  canRun: PropTypes.bool,
  canDelete: PropTypes.bool,
  tips: PropTypes.object,
  fromUrl: PropTypes.string,
  navigate: PropTypes.func.isRequired,
  onPin: PropTypes.func.isRequired,
  onRerun: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

export default SelectionBar;
