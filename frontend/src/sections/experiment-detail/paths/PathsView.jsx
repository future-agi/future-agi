// The Paths tab (R4 implementation, R4-SPEC D14): which way a run's tries go, and
// how often each way fails. Answer first (PathSentence: the path that
// fails most, with where node identity comes from), then `Top paths` and
// the run's aggregate graph (AgentGraph / AgentPath). `Compare with ▾`
// adds per-run shares, `Only in` chips and the overlay graph.
// URL: `prun`, `pcmp` (`none` = no compare), `pmode=graph|sankey|table`,
// `pfail=1` (failing paths only). Keys (surface `paths`): J/K, Enter, G, I.
import React, { useLayoutEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  Chip,
  IconButton,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useRunConfigs } from "src/api/develop/r2";
import { useRunPaths } from "src/api/develop/r4";
import { absentTemplateOf } from "src/launch/absentPathGuard";
import { isLaunchBuild } from "src/launch/launchSwitch";
import { runLabel, runShortName } from "src/sections/common/Runs/runLabel";
import { useRunColors } from "src/sections/common/Runs/runColors";
import EmptyState from "src/sections/common/ux/EmptyState";
import ErrorState from "src/sections/common/ux/ErrorState";
import useShortcuts from "src/sections/common/ux/useShortcuts";
import { ItemsMenu, useLayoutPrefs } from "src/sections/common/ux/oneview";
import {
  resultsGridHref,
  taskCompareHref,
} from "src/sections/common/Analysis/analysisLinks";
import {
  comparePaths,
  featuredPath,
} from "src/sections/common/Trajectory/pathModel";
import ViewSwitch from "src/sections/common/Trajectory/ViewSwitch";
import PathSentence from "./PathSentence";
import PathsTable, { PATH_COLUMNS } from "./PathsTable";
import PathsGraph from "./PathsGraph";
import PathsCompare from "./PathsCompare";
import StepCompareTable from "./StepCompareTable";
import { triesThrough } from "./stepCompare";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { selectionGroupsLine } from "../matrix/comparableRuns";
import { useRefusedRuns } from "../matrix/runCatalog";
import { useRootCauses } from "../matrix/useMatrixData";
import { useIterateStore } from "../iterate/iterateStore";
import { canIterate, llmNodes } from "../iterate/iterateModel";
import { VIEWER_TIP } from "../iterate/IterateButton";
import usePagePair from "./usePagePair";
import { causeForPath, fixReasonOf, fixTargetOf, ownerNodeOf } from "./fixPath";

const count = (n) => Number(n).toLocaleString("en-US");
/** Why a run has no paths: `scored` = its tries with a verdict. */
const noPathsText = ({ scored }, label = "this run") =>
  scored > 0
    ? `None of the ${count(scored)} scored tries of ${label} has a trace that can be read, so there are no paths.`
    : `No try of ${label} has a pass/fail result, so there are no paths.`;
/** The scored tries the paths leave out, or null. */
const leftOutText = (agg, label) => {
  const n = (agg?.scored ?? 0) - (agg?.attempts ?? 0);
  return n > 0 && agg.attempts > 0
    ? `${label}: ${count(n)} of ${count(agg.scored)} scored tries left out, their trace can't be read.`
    : null;
};
const TOP = 5;
// The most paths listed, and steps drawn, at once: a run can take thousands.
const MAX_ROWS = 200;
const MAX_STEPS = 200;
const WIDE = 1100;
const MODES = ["graph", "sankey", "table"];
const MODE_OPTIONS = {
  graph: {
    label: "Graph",
    icon: "solar:routing-2-linear",
    tip: "Graph — the run's paths as one graph (G)",
  },
  sankey: {
    label: "Sankey",
    icon: "solar:graph-linear",
    tip: "Sankey — how many tries flow through each step",
  },
  table: {
    label: "Table",
    icon: "solar:table-linear",
    tip: "Table — paths only, full width (G)",
  },
};

function useWidth(ref) {
  const [w, setW] = useState(0);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(([e]) =>
      setW(Math.round(e.contentRect.width)),
    );
    ro.observe(el);
    return () => ro.disconnect();
  }, [ref]);
  return w;
}

// A run whose config hasn't loaded yet has no name (never its raw id).
const nameOf = (run) =>
  run && !run.pending
    ? [runLabel(run), runShortName(run)].filter(Boolean).join(" ")
    : "";

const NOT_IN_RELEASE = "Not available in this release";
const END = "__end__";
/** Paths containing the node (by name), for `I` / node click. Every path
 * goes through End (the last row of `Steps compared`). */
const throughNode = (steps, node) =>
  node === END || (steps ?? []).some((s) => s.name === node);

export default function PathsView({
  datasetId,
  experimentId,
  runIds = [],
  runsLoading = false,
  baselineId: baselineProp,
}) {
  const [sp, setSp] = useSearchParams();
  const navigate = useNavigate();
  const location = useLocation();
  const rootRef = useRef(null);
  const width = useWidth(rootRef);
  const wide = width === 0 || width >= WIDE;
  const set = (patch) =>
    setSp(
      (prev) => {
        const next = new URLSearchParams(prev);
        Object.entries(patch).forEach(([k, v]) =>
          v == null || v === "" ? next.delete(k) : next.set(k, v),
        );
        return next;
      },
      { replace: true },
    );

  const { data: cfg, held: runsHeld } = useRunConfigs(datasetId, {
    enabled: Boolean(datasetId),
  });
  const runs = useMemo(() => {
    const byId = new Map((cfg?.results ?? []).map((r) => [r.run_id, r]));
    return runIds.map((id) => byId.get(id) ?? { run_id: id, pending: true });
  }, [cfg, runIds]);
  const runOf = (id) => runs.find((r) => r.run_id === id) ?? null;

  // iterate r1 G3 (P4): Paths opens on the page's pair — the candidate the
  // header names vs the page's baseline (usePagePair).
  const { baselineId, candidateId: candidate } = usePagePair({
    datasetId,
    experimentId,
    runIds,
    baselineId: baselineProp,
    search: sp.toString(),
  });
  const urlRun = sp.get("prun");
  const prun = runIds.includes(urlRun)
    ? urlRun
    : candidate ?? runIds.find((id) => id !== baselineId) ?? runIds[0] ?? null;
  const urlCmp = sp.get("pcmp");
  const pcmp =
    urlCmp === "none"
      ? null
      : runIds.includes(urlCmp) && urlCmp !== prun
        ? urlCmp
        : baselineId && baselineId !== prun && runIds.includes(baselineId)
          ? baselineId
          : null;
  const mode = MODES.includes(sp.get("pmode"))
    ? sp.get("pmode")
    : wide
      ? "graph"
      : "table";
  const failingOnly = sp.get("pfail") === "1";

  const colorMap = useRunColors(runIds, baselineId);
  const colors = {
    a: colorMap[prun]?.solid ?? null,
    b: pcmp ? colorMap[pcmp]?.solid ?? null : null,
  };
  const labelOf = (id) => {
    const r = runOf(id);
    return r && !r.pending ? runLabel(r) : "";
  };

  // Keep the release line even with all-on visibility: a contract is no claim.
  const pathsHeld =
    isLaunchBuild() &&
    Boolean(absentTemplateOf("/model-hub/r4/runs/launch-check/paths/"));
  const A = useRunPaths(prun, { enabled: !pathsHeld && Boolean(prun) });
  const B = useRunPaths(pcmp, { enabled: !pathsHeld && Boolean(pcmp) });
  const agg = pathsHeld || A.held ? null : A.data ?? null;
  const cmpAgg = !pathsHeld && !B.held && pcmp ? B.data ?? null : null;
  // A run without paths has nothing to line up: the page says so instead of
  // calling every path new.
  const compare = Boolean(cmpAgg?.paths?.length);
  // An older server without the paths route: one notice that opens Matrix,
  // no toolbar of dead controls.
  const notInRelease = pathsHeld || Boolean(A.held);
  const labels = {
    a: labelOf(prun) || agg?.label || "This run",
    b: pcmp ? labelOf(pcmp) || cmpAgg?.label || "the other run" : null,
  };

  const [prefs, patchPrefs, resetPrefs] = useLayoutPrefs("paths");
  const optional = prefs.extras?.pathCols ?? [];
  const edgeLabels = Boolean(prefs.extras?.edgeLabels);
  const [showAll, setShowAll] = useState(false);
  const [node, setNode] = useState(null);
  const [cursor, setCursor] = useState(0);
  const [menu, setMenu] = useState(null);

  const allRows = useMemo(() => {
    if (!agg) return [];
    return compare ? comparePaths(agg, cmpAgg) : agg.paths ?? [];
  }, [agg, cmpAgg, compare]);
  const filtered = allRows.filter((r) => {
    const p = compare ? r.a ?? r.b : r;
    if (failingOnly && !(compare ? r.failA > 0 || r.failB > 0 : r.failed > 0))
      return false;
    if (node && !throughNode(p.steps, node)) return false;
    return true;
  });
  const rows = filtered.slice(0, showAll || node ? MAX_ROWS : TOP);
  const cur = Math.min(cursor, Math.max(0, rows.length - 1));

  // iterate r1 G3 (P1): `Fix this path` → Test a fix on the run the path
  // fails in, on the node that emitted the failing step, with the reason.
  const { role } = useAuthContext();
  const canEdit = Boolean(RolePermission.DATASETS[PERMISSIONS.UPDATE][role]);
  const setUpsLine = selectionGroupsLine(useRefusedRuns(runIds));
  const causesQ = useRootCauses(
    { datasetId, runIds, baselineId },
    { enabled: Boolean(agg?.paths?.length) },
  );
  // dataset integration FE-0: `Fix this path` only for a run Test a fix applies to.
  const fixTarget = (r) => {
    const t = fixTargetOf(r, { compare, prun, pcmp });
    const run = t ? runOf(t.runId) : null;
    return t && (!run || canIterate(run)) ? t : null;
  };
  const fixFor = (r) => {
    const t = fixTarget(r);
    return t
      ? { ...t, label: nameOf(runOf(t.runId)) || labelOf(t.runId) }
      : null;
  };
  const fixPath = (r) => {
    const t = fixTarget(r);
    if (!t || !canEdit) return;
    const run = runOf(t.runId);
    const cause = causeForPath(causesQ.data?.causes, t.runId, t.path);
    useIterateStore.getState().open({
      runId: t.runId,
      entry: {
        runId: t.runId,
        // v2.1 g4 (dock:fix-reason): the fix runs on this path's rows, not
        // every failing row of the run.
        scope: t.path.example_rows?.length ? "rows" : "failed",
        rows: t.path.example_rows ?? [],
        change: null,
        cause: cause?.id ?? null,
        node: ownerNodeOf(t.path, llmNodes(run?.config), cause),
        reason: fixReasonOf(t.path, cause),
        pathId: t.path.id,
      },
    });
  };

  // Side by side needs two runs. One run's example opens in its results: the
  // answer, the scores and `View trace`.
  const exampleHref = (rowId) =>
    pcmp
      ? taskCompareHref({
          datasetId,
          runIds: [prun, pcmp],
          baselineId: pcmp,
          rowId,
          rail: "differ",
        })
      : resultsGridHref({
          mode: experimentId ? "experiment" : "compare",
          datasetId,
          experimentId,
          runIds,
          baselineId: prun,
          row: rowId,
        });
  const openExamples = (r) => {
    const p = compare ? r?.a ?? r?.b : r;
    const first = p?.example_rows?.[0];
    if (first) navigate(exampleHref(first));
  };

  useShortcuts(
    "paths",
    {
      next: () => setCursor((c) => Math.min(rows.length - 1, c + 1)),
      prev: () => setCursor((c) => Math.max(0, c - 1)),
      open: () => openExamples(rows[cur]),
      graphView: () => set({ pmode: mode === "table" ? "graph" : "table" }),
      inspectNode: () => {
        const p = compare ? rows[cur]?.a ?? rows[cur]?.b : rows[cur];
        const steps = p?.steps ?? [];
        if (!steps.length) return;
        const at = node ? steps.findIndex((s) => s.name === node) : -1;
        setNode(steps[(at + 1) % steps.length].name);
      },
    },
    { enabled: Boolean(agg?.paths?.length) },
  );

  const runMenuItems = (which) =>
    which === "prun"
      ? runs.map((r) => ({
          id: r.run_id,
          label: nameOf(r),
          secondary: r.run_id === baselineId ? "Baseline" : undefined,
          checked: r.run_id === prun,
          run: () => {
            set({
              prun: r.run_id,
              ...(r.run_id === pcmp ? { pcmp: null } : {}),
            });
            setNode(null);
            setCursor(0);
          },
        }))
      : [
          ...runs
            .filter((r) => r.run_id !== prun)
            .map((r) => ({
              id: r.run_id,
              label: nameOf(r),
              secondary: r.run_id === baselineId ? "Baseline" : undefined,
              checked: r.run_id === pcmp,
              run: () => set({ pcmp: r.run_id }),
            })),
          { divider: true },
          {
            id: "none",
            label: "Don't compare",
            icon: "solar:close-linear",
            checked: !pcmp,
            run: () => set({ pcmp: "none" }),
          },
        ];
  const colItems = [
    ...PATH_COLUMNS.filter((c) => !c.always && (compare || !c.compareOnly)).map(
      (c) => ({
        id: c.id,
        label: c.label,
        checked: optional.includes(c.id),
        run: () =>
          patchPrefs({
            extras: {
              pathCols: optional.includes(c.id)
                ? optional.filter((x) => x !== c.id)
                : [...optional, c.id],
            },
          }),
      }),
    ),
    { divider: true },
    {
      id: "labels",
      label: "Edge labels on the graph",
      checked: edgeLabels,
      run: () =>
        patchPrefs({ extras: { edgeLabels: edgeLabels ? undefined : true } }),
    },
    {
      id: "reset",
      label: "Reset layout",
      icon: "solar:restart-linear",
      run: () => resetPrefs(),
    },
  ];

  // ------------------------------------------------------------ states
  let content;
  if (!prun && !runsLoading)
    content = (
      <EmptyState
        icon="solar:git-branch-linear"
        title="No runs to show paths for"
        body={
          experimentId
            ? "Paths need runs that record each try, and this experiment has none to show. Its results are on Data."
            : "Run an experiment on this dataset; each run's paths show here."
        }
      />
    );
  else if (A.isError && !agg)
    content = (
      <ErrorState
        thing="this run's paths"
        error={A.error}
        onRetry={() => A.refetch()}
        requestId={A.error?.response?.headers?.["x-request-id"]}
      />
    );
  else if (!agg)
    content = (
      <Stack gap={1} sx={{ p: 2 }} data-testid="paths-loading">
        <Skeleton width="70%" height={24} />
        <Skeleton width="40%" height={16} />
        {Array.from({ length: TOP }).map((_, i) => (
          <Skeleton key={i} variant="rounded" height={36} />
        ))}
      </Stack>
    );
  else if (!agg.paths?.length)
    content = (
      <EmptyState
        icon="solar:graph-down-linear"
        title={`${labels.a} has no paths`}
        body={noPathsText(agg)}
      />
    );
  else {
    const nodeCount = Math.max(
      agg.graph?.nodes?.length ?? 0,
      compare ? cmpAgg.graph?.nodes?.length ?? 0 : 0,
    );
    const graphPane =
      mode === "table" ? null : nodeCount > MAX_STEPS ? (
        <Typography typography="s2" color="text.secondary" sx={{ p: 2 }}>
          {`More than ${MAX_STEPS} different steps are too many to draw. Choose Table to see the paths.`}
        </Typography>
      ) : compare && mode === "graph" ? (
        <PathsCompare
          // P4: the legend names the runs (`Only in #2D Claude Code`).
          names={{
            a: nameOf(runOf(prun)) || labels.a,
            b: nameOf(runOf(pcmp)) || labels.b,
          }}
          agg={agg}
          compareAgg={cmpAgg}
          labels={labels}
          colors={colors}
          edgeLabels={edgeLabels}
          onNodeClick={(id) => setNode(id === node ? null : id)}
        />
      ) : (
        <PathsGraph
          agg={agg}
          mode={mode}
          edgeLabels={edgeLabels}
          selected={node}
          onNodeClick={(id) => setNode(id === node ? null : id)}
        />
      );
    const table = (
      <Stack sx={{ minHeight: 0, minWidth: 0, flex: 1 }}>
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          sx={{ px: 1, pb: 0.5, minHeight: 28 }}
        >
          <Typography typography="s2" fontWeight="fontWeightSemiBold">
            Top paths
          </Typography>
          {node ? (
            <Chip
              size="small"
              label={`Through ${node === END ? "End" : node}`}
              onDelete={() => setNode(null)}
            />
          ) : null}
          <Box sx={{ flex: 1 }} />
          {(showAll || node) && filtered.length > MAX_ROWS ? (
            <Typography typography="s3" color="text.secondary">
              {`First ${MAX_ROWS} of ${count(filtered.length)} paths`}
            </Typography>
          ) : null}
          {filtered.length > TOP && !node ? (
            <Button
              size="small"
              color="inherit"
              onClick={() => setShowAll((v) => !v)}
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {showAll
                ? `Top ${TOP} only`
                : filtered.length > MAX_ROWS
                  ? `Show ${MAX_ROWS} of ${count(filtered.length)} paths`
                  : `Show all paths (${filtered.length})`}
            </Button>
          ) : null}
        </Stack>
        {rows.length ? (
          <PathsTable
            rows={rows}
            compare={compare}
            labels={labels}
            colors={colors}
            columns={optional}
            cursor={cur}
            onCursor={setCursor}
            onOpen={openExamples}
            sideBySide={Boolean(pcmp)}
            fixFor={fixFor}
            onFix={fixPath}
            fixDisabledReason={canEdit ? null : VIEWER_TIP}
          />
        ) : (
          <Typography typography="s2" color="text.secondary" sx={{ p: 2 }}>
            {failingOnly
              ? "No path fails. Turn off Failing paths only to see every path."
              : "No path goes through this step."}
          </Typography>
        )}
      </Stack>
    );
    // The sentence's path (fails most), as a table row for `Open examples`.
    const fp = featuredPath(agg);
    const featured = fp
      ? allRows.find((r) => r.id === fp.id) ?? null
      : rows[0] ?? null;
    const exN = Math.min(
      3,
      (compare ? featured?.a ?? featured?.b : featured)?.example_rows?.length ??
        0,
    );
    // What the numbers below leave out, and why there is no comparison.
    const notes = [
      leftOutText(agg, labels.a),
      compare ? leftOutText(cmpAgg, labels.b) : null,
      cmpAgg && !compare
        ? `Nothing is compared. ${noPathsText(cmpAgg, labels.b)}`
        : null,
      setUpsLine
        ? `Scores aren't compared across all of these runs. ${setUpsLine}`
        : null,
    ].filter(Boolean);
    // Only beside a graph do the paths need a fixed height.
    const paneHeight = compare && graphPane ? 440 : null;
    content = (
      <Stack
        sx={{
          flex: 1,
          minHeight: 0,
          gap: 1.5,
          // the interface contract: with the per-step table below, the pane scrolls and
          // the paths + graph keep their height.
          ...(compare ? { overflowY: "auto" } : {}),
        }}
      >
        <PathSentence
          agg={agg}
          compareAgg={compare ? cmpAgg : null}
          label={labels.a}
          compareLabel={labels.b}
          action={
            exN ? (
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={() => openExamples(featured)}
                startIcon={
                  <Iconify icon="solar:transfer-horizontal-linear" width={14} />
                }
                sx={{ flexShrink: 0, ml: "auto", whiteSpace: "nowrap" }}
              >
                {pcmp
                  ? `Open ${exN} ${exN === 1 ? "example" : "examples"} side by side`
                  : "Open an example"}
              </Button>
            ) : null
          }
        />
        {notes.map((note) => (
          <Typography
            key={note}
            typography="s2"
            color="text.secondary"
            data-testid="paths-note"
          >
            {note}
          </Typography>
        ))}
        {pcmp && B.isError && !B.held && !cmpAgg ? (
          <Stack direction="row" alignItems="center" gap={1} role="alert">
            <Typography typography="s2" color="text.secondary">
              {`Couldn't load the paths of ${labels.b}, so nothing is compared.`}
            </Typography>
            <Button size="small" color="inherit" onClick={() => B.refetch()}>
              Retry
            </Button>
          </Stack>
        ) : null}
        <Box
          sx={{
            flex: compare ? "0 0 auto" : 1,
            minHeight: paneHeight ?? 0,
            height: paneHeight ?? undefined,
            display: "flex",
            flexDirection: wide ? "row" : "column",
            gap: 1.5,
          }}
        >
          {!wide && graphPane ? null : table}
          {graphPane ? (
            <Box
              sx={{
                flex: wide ? "0 0 46%" : 1,
                minWidth: 0,
                minHeight: 320,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                overflow: "hidden",
              }}
            >
              {graphPane}
            </Box>
          ) : null}
        </Box>
        {/* the interface contract (CP-08): per-step metrics, baseline → candidate. */}
        {compare ? (
          <Box sx={{ flexShrink: 0, overflowX: "auto" }}>
            <StepCompareTable
              baseAgg={cmpAgg}
              candAgg={agg}
              labels={{ base: labels.b, cand: labels.a }}
              selected={node}
              onSelect={(id) => setNode(id === node ? null : id)}
              onOpenTries={(id) => {
                const rowId = triesThrough([agg, cmpAgg], id)[0];
                if (rowId) navigate(exampleHref(rowId));
              }}
            />
          </Box>
        ) : null}
      </Stack>
    );
  }

  // The server has no paths route (an older one): one plain notice and no
  // controls. Matrix (and Side by side from a Matrix row) answers there.
  if (notInRelease)
    return (
      <Stack
        ref={rootRef}
        sx={{ px: 2.5, py: 1.5, flex: 1, minHeight: 0 }}
        data-testid="paths-view"
      >
        <EmptyState
          icon="solar:git-branch-linear"
          title={
            <span data-testid="paths-not-in-release">{NOT_IN_RELEASE}</span>
          }
          body="The server does not answer Paths. Matrix shows every try, and Side by side from a Matrix row compares two tries step by step."
          actions={[
            {
              label: "Open Matrix",
              icon: "solar:table-linear",
              href: `${location.pathname.replace(/\/paths\/?$/, "/matrix")}${location.search}`,
            },
          ]}
        />
      </Stack>
    );

  const emptyPaths =
    !prun || (!A.isLoading && !A.isError && Boolean(agg) && !agg.paths?.length);

  return (
    <Stack
      ref={rootRef}
      sx={{ px: 2.5, py: 1.5, flex: 1, minHeight: 0, gap: 1.5 }}
      data-testid="paths-view"
    >
      <Stack direction="row" alignItems="center" gap={1} flexWrap="wrap">
        <Button
          size="small"
          color="inherit"
          onClick={(e) => setMenu({ el: e.currentTarget, which: "prun" })}
          disabled={!runIds.length || Boolean(runsHeld && !cfg)}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
          sx={{ typography: "s2", border: "1px solid", borderColor: "divider" }}
          data-testid="paths-run"
        >
          <Box
            component="span"
            sx={{
              width: 8,
              height: 8,
              borderRadius: "50%",
              bgcolor: colors.a,
              mr: 0.75,
            }}
          />
          {nameOf(runOf(prun)) ||
            agg?.label ||
            (cfg ? "Pick a run" : runsHeld ? NOT_IN_RELEASE : "Loading runs…")}
        </Button>
        <Button
          size="small"
          color="inherit"
          disabled={emptyPaths}
          onClick={(e) => setMenu({ el: e.currentTarget, which: "pcmp" })}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
          sx={{ typography: "s2" }}
          data-testid="paths-compare"
        >
          {pcmp ? `Compare with ${labels.b}` : "Compare with"}
        </Button>
        <Box sx={{ flex: 1 }} />
        {/* P4: 32 px targets for Graph · Sankey · Table. */}
        <Box
          sx={{
            minWidth: 0,
            "& .MuiToggleButtonGroup-root .MuiToggleButton-root": {
              minHeight: 32,
            },
          }}
        >
          <ViewSwitch
            value={mode}
            disabled={emptyPaths}
            onChange={(v) => set({ pmode: v })}
            options={MODES}
            labels={MODE_OPTIONS}
            ariaLabel="Paths view"
          />
        </Box>
        <CustomTooltip
          show
          size="small"
          type="black"
          title="Show only paths with at least one failed try"
        >
          <Button
            size="small"
            disabled={emptyPaths}
            color={failingOnly ? "primary" : "inherit"}
            onClick={() => set({ pfail: failingOnly ? null : "1" })}
            startIcon={<Iconify icon="solar:filter-linear" width={14} />}
            sx={{ typography: "s2" }}
          >
            {failingOnly ? "Failing paths only" : "Filter"}
          </Button>
        </CustomTooltip>
        <CustomTooltip
          show
          size="small"
          type="black"
          title="Columns and graph labels"
        >
          <IconButton
            size="small"
            disabled={emptyPaths}
            aria-label="Columns and graph labels"
            onClick={(e) => setMenu({ el: e.currentTarget, which: "cols" })}
          >
            <Iconify icon="solar:tuning-2-linear" width={16} />
          </IconButton>
        </CustomTooltip>
        <ItemsMenu
          open={Boolean(menu)}
          anchorEl={menu?.el}
          onClose={() => setMenu(null)}
          items={
            menu?.which === "cols"
              ? colItems
              : menu
                ? runMenuItems(menu.which)
                : []
          }
        />
      </Stack>
      {content}
    </Stack>
  );
}

PathsView.propTypes = {
  datasetId: PropTypes.string,
  experimentId: PropTypes.string,
  runIds: PropTypes.arrayOf(PropTypes.string),
  /** The runs are still being read, so an empty `runIds` says nothing yet. */
  runsLoading: PropTypes.bool,
  baselineId: PropTypes.string,
};
