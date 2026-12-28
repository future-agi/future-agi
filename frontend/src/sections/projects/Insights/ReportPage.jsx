import React, {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Divider,
  IconButton,
  InputBase,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import Iconify from "src/components/iconify";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { useRouter } from "src/routes/hooks";
import { paths } from "src/routes/paths";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { UNITS } from "src/sections/projects/observePopulation";
import {
  VIEWER_CANT_RUN,
  useCanStartRuns,
} from "src/sections/projects/runPermission";
import AskPanel from "./AskPanel";
import CategoryExplorer from "./CategoryExplorer";
import CategoryTable from "./CategoryTable";
import ChangeCards from "./ChangeCards";
import CompareGroups from "./CompareGroups";
import EditDrawer from "./EditDrawer";
import ExamplePanel from "./ExamplePanel";
import Findings from "./Findings";
import Highlights from "./Highlights";
import MethodNote, { MethodInfo } from "./MethodNote";
import RerunDialog from "./RerunDialog";
import RunProgress from "./RunProgress";
import TrendCard from "./TrendCard";
import {
  deleteConfig,
  failedRunNext,
  forgetConfig,
  insightsErrorMessage,
  insightsKeys,
  patchConfig,
  projectMissing,
  runFailureReason,
  useInsightsConfig,
  useInsightsRun,
} from "./insightsApi";
import { buildSegments, resultTops } from "./insightsDistribution";
import { checksText } from "./insightsFindings";
import { formatCount, runOutcome, runReadAny } from "./insightsFormat";
import { useCancellable } from "./insightsHooks";
import { isRunActive, lensFor, unitTitle } from "./insightsLenses";
import { readOnce, reportMetaParts, summaryIncomplete } from "./insightsReport";
import { shownScopeLabel } from "./insightsScope";
import { ReportProvider, useReportModel } from "./reportContext";
import { ErrorState, ToneChip } from "./parts";

const CONTENT_WIDTH = 1180;

// Run now is the Observe page's main action. In the hub it is a secondary
// action beside Edit, and the rail's New report is the main one. Set per
// page, not by a selection.
const RUN_NOW_BUTTON = {
  hub: { variant: "outlined", color: "inherit" },
  observe: { variant: "contained", color: "primary" },
};

// The report's name, renamed in place: click it (or the pencil), Enter saves,
// Escape cancels. `question`, when given, is the name's tooltip.
function InlineName({ config, question }) {
  const queryClient = useQueryClient();
  const canRun = useCanStartRuns();
  const { inHub } = useInsightsHub();
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState(config.name);
  const cancelled = useRef(false);
  const saving = useCancellable("The report could not be renamed.");
  const save = () =>
    saving.run(async () => {
      const name = value.trim();
      if (cancelled.current || !name || name === config.name) {
        cancelled.current = false;
        setValue(config.name);
        setEditing(false);
        return null;
      }
      const updated = await patchConfig(config.id, {
        name: name.slice(0, 255),
      });
      queryClient.setQueryData(insightsKeys.config(config.id), (current) =>
        current ? { ...current, name: updated?.name || name } : current,
      );
      queryClient.invalidateQueries({ queryKey: ["insights", "configs"] });
      if (inHub) enqueueSnackbar("Report renamed", { variant: "success" });
      setEditing(false);
      return updated;
    });
  if (editing)
    return (
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <InputBase
          autoFocus
          fullWidth
          value={value}
          onChange={(event) => setValue(event.target.value.slice(0, 255))}
          onBlur={save}
          // The whole name is selected on open, so typing replaces it.
          onFocus={(event) => event.target.select?.()}
          onKeyDown={(event) => {
            // Enter commits through blur, so the name is saved once.
            if (event.key === "Enter") event.currentTarget.blur();
            if (event.key === "Escape") {
              cancelled.current = true;
              setValue(config.name);
              setEditing(false);
            }
          }}
          inputProps={{ "aria-label": "Report name" }}
          disabled={saving.state.status === "busy"}
          sx={{
            typography: "m1",
            fontWeight: 600,
            px: 0.75,
            ml: -0.75,
            borderRadius: 0.75,
            outline: "1px solid",
            outlineColor: "border.focus",
          }}
        />
        {saving.state.status === "error" && (
          <Typography variant="caption" color="status.danger.fg">
            {saving.state.error}
          </Typography>
        )}
      </Box>
    );
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.25}
      sx={{ minWidth: 0 }}
    >
      <Typography
        variant="m1"
        component="h1"
        fontWeight={600}
        noWrap
        title={
          question ||
          (canRun ? `${config.name} · click to rename` : config.name)
        }
        onClick={() => {
          if (!canRun) return;
          cancelled.current = false;
          setValue(config.name);
          setEditing(true);
        }}
        sx={{ cursor: canRun ? "text" : "default", minWidth: 0 }}
      >
        {config.name}
      </Typography>
      <IconButton
        size="small"
        aria-label="Rename report"
        disabled={!canRun}
        onClick={() => {
          cancelled.current = false;
          setValue(config.name);
          setEditing(true);
        }}
        sx={{ color: "text.subtitle" }}
      >
        <Iconify icon="solar:pen-linear" width={14} />
      </IconButton>
    </Stack>
  );
}

InlineName.propTypes = {
  config: PropTypes.object.isRequired,
  question: PropTypes.string,
};

export function ReportHeader({
  config,
  run,
  busy,
  onRunNow,
  onEdit,
  onRediscover,
  onDelete,
  onDetails,
}) {
  const [anchor, setAnchor] = useState(null);
  const canRun = useCanStartRuns();
  const { inHub } = useInsightsHub();
  const lens = lensFor(run?.settings?.lens || config.lens);
  // The run's own scope, labelled or not, else the report's latest run's.
  const scope =
    shownScopeLabel(run?.scope) || shownScopeLabel(config.latest_run?.scope);
  return (
    <Stack
      direction="row"
      flexWrap="wrap"
      columnGap={2}
      rowGap={1}
      alignItems="flex-start"
      justifyContent="space-between"
    >
      {/* Where the name would have less than 240px beside the actions, they
          go under it. */}
      <Box sx={{ minWidth: 0, flex: "1 1 240px" }}>
        {/* In the hub the report's question is its name's tooltip, not a
            second heading over the findings. */}
        <InlineName
          key={config.name}
          config={config}
          question={
            inHub
              ? run?.settings?.question || config.question || undefined
              : undefined
          }
        />
        <Stack
          direction="row"
          alignItems="center"
          useFlexGap
          flexWrap="wrap"
          sx={{ mt: 0.5 }}
        >
          {/* In the hub, what the report reads is one chip, as the design
              has it: its lens and the run's scope are the chip's tooltip. */}
          {inHub && (
            <ToneChip
              label={unitTitle(config.unit)}
              icon="solar:layers-minimalistic-linear"
              title={[
                "What this report reads",
                lens.key === "custom" ? "Custom question" : lens.title,
                scope,
              ]
                .filter(Boolean)
                .join(" · ")}
              sx={{ mr: 1 }}
            />
          )}
          {/* What the report reads, as one meta line. */}
          <Typography
            component="span"
            data-testid="report-meta"
            sx={{
              typography: "s1",
              color: "text.subtitle",
              fontVariantNumeric: "tabular-nums",
              "&:empty": { display: "none" },
            }}
          >
            {!inHub && `${unitTitle(config.unit)} · `}
            {!inHub && (lens.key === "custom" ? "Custom question" : lens.title)}
            {!inHub && scope && (
              <>
                {" · "}
                <Tooltip describeChild arrow title="What this run read">
                  <span>{scope}</span>
                </Tooltip>
              </>
            )}
            {summaryIncomplete(run) && (
              <>
                {inHub ? "" : " · "}
                <Tooltip
                  describeChild
                  arrow
                  title="Analysis is complete, but the summary did not finish or pass verification."
                >
                  <Box
                    component="span"
                    sx={{ color: (theme) => theme.palette.status.warning.fg }}
                  >
                    Partial report
                  </Box>
                </Tooltip>
              </>
            )}
          </Typography>
          {/* In the hub the method is the ⓘ on the run's meta line. */}
          {run && !inHub && (
            <Box
              component="button"
              type="button"
              onClick={onDetails}
              sx={{
                ml: 1,
                p: 0,
                border: 0,
                bgcolor: "transparent",
                font: "inherit",
                typography: "s1",
                color: "text.secondary",
                cursor: "pointer",
                textDecoration: "underline",
                textDecorationColor: "transparent",
                "&:hover": {
                  color: "text.primary",
                  textDecorationColor: "inherit",
                },
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              Details
            </Box>
          )}
        </Stack>
        {!canRun && (
          <Typography
            variant="caption"
            color="text.secondary"
            component="p"
            sx={{ mt: 0.75 }}
          >
            {VIEWER_CANT_RUN}
          </Typography>
        )}
      </Box>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ flexShrink: 0 }}
      >
        <Button
          size="small"
          {...RUN_NOW_BUTTON[inHub ? "hub" : "observe"]}
          startIcon={<Iconify icon="solar:play-linear" width={14} />}
          onClick={onRunNow}
          disabled={busy || !canRun}
        >
          {busy ? "Running…" : "Run now"}
        </Button>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          startIcon={<Iconify icon="solar:settings-linear" width={14} />}
          onClick={onEdit}
          disabled={!canRun}
        >
          Edit
        </Button>
        <IconButton
          size="small"
          aria-label="More report actions"
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ border: "1px solid", borderColor: "divider" }}
        >
          <Iconify icon="solar:menu-dots-bold" width={16} />
        </IconButton>
        <Menu
          anchorEl={anchor}
          open={Boolean(anchor)}
          onClose={() => setAnchor(null)}
          anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
          transformOrigin={{ vertical: "top", horizontal: "right" }}
        >
          <MenuItem
            disabled={!config.has_taxonomy || busy || !canRun}
            onClick={() => {
              setAnchor(null);
              onRediscover();
            }}
            sx={{ maxWidth: 340, whiteSpace: "normal" }}
          >
            <ListItemIcon>
              <Iconify icon="solar:widget-add-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              primary="Rediscover categories"
              secondary="Runs reuse this report's categories so their shares compare. Rediscover to let the next run find new ones."
              secondaryTypographyProps={{ variant: "caption" }}
            />
          </MenuItem>
          {/* The destructive item, after a divider as the design's menu
              has it. The design system keeps it plain: red is only on the
              confirm button. */}
          <Divider />
          <MenuItem
            disabled={!canRun}
            onClick={() => {
              setAnchor(null);
              onDelete();
            }}
          >
            <ListItemIcon sx={{ color: "inherit" }}>
              <Iconify icon="solar:trash-bin-trash-linear" width={16} />
            </ListItemIcon>
            <ListItemText>Delete report</ListItemText>
          </MenuItem>
        </Menu>
      </Stack>
    </Stack>
  );
}

ReportHeader.propTypes = {
  config: PropTypes.object.isRequired,
  run: PropTypes.object,
  busy: PropTypes.bool,
  onRunNow: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
  onRediscover: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
  onDetails: PropTypes.func.isRequired,
};

function ReportSkeleton() {
  return (
    <Box sx={{ px: 3, pt: 2.5, maxWidth: CONTENT_WIDTH, mx: "auto" }}>
      <Skeleton variant="text" width={320} height={32} />
      <Skeleton variant="text" width={220} />
      <Skeleton variant="rounded" height={248} sx={{ mt: 2 }} />
      <Skeleton variant="text" width="60%" height={36} sx={{ mt: 3 }} />
      <Stack spacing={1.5} sx={{ mt: 1.5 }}>
        {[0, 1, 2].map((i) => (
          <Skeleton key={i} variant="rounded" height={64} />
        ))}
      </Stack>
    </Box>
  );
}

// The run's meta line inside the hub: "108 sessions · 39 users · Oct 9–15",
// the full line ("… sampled of 108 · 72 analysed …") as its tooltip, and the
// method behind an ⓘ.
function HubRunMeta({ run, config, meta, summary, engine }) {
  const shortened =
    meta.length >= 4 && meta[0].includes(" sampled of ")
      ? [meta[0].split(" sampled of ")[0], ...meta.slice(2)]
      : meta;
  const full = meta.join(" · ");
  const short = shortened.join(" · ");
  // How the findings held up, as the design's Checks row and the ⓘ's
  // tooltip read it: "3 findings verified · 0 dropped". The verdict is read
  // from where the run's engine records it, as the findings read it.
  const checks = checksText(summary, engine) || undefined;
  const line = (
    <Typography
      component="span"
      data-testid="report-run-meta"
      sx={{
        typography: "s1",
        color: "text.secondary",
        fontVariantNumeric: "tabular-nums",
      }}
    >
      {short}
    </Typography>
  );
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      {short !== full ? (
        <Tooltip describeChild arrow title={full}>
          {line}
        </Tooltip>
      ) : (
        line
      )}
      <MethodInfo run={run} config={config} checks={checks} />
    </Stack>
  );
}

HubRunMeta.propTypes = {
  run: PropTypes.object.isRequired,
  config: PropTypes.object.isRequired,
  meta: PropTypes.arrayOf(PropTypes.string).isRequired,
  summary: PropTypes.object,
  engine: PropTypes.object,
};

/** A completed run: question, findings, changes, highlights, categories. */
export function ReportBody({
  config,
  run,
  lens,
  methodOpen,
  onMethod,
  focus,
  singleRun,
}) {
  const { inHub } = useInsightsHub();
  const result = run.result || {};
  const meta = reportMetaParts(run, lens);
  const categories = result.categories || [];
  return (
    <Stack spacing={3.5}>
      <Box>
        {inHub ? (
          <HubRunMeta
            run={run}
            config={config}
            meta={meta}
            summary={result.summary}
            engine={result.engine}
          />
        ) : (
          <>
            <Typography variant="m1" component="h2" sx={{ fontWeight: 600 }}>
              {run.settings?.question || config.question}
            </Typography>
            <Typography
              variant="body2"
              color="text.secondary"
              sx={{
                mt: 0.5,
                typography: "m3",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {meta.join(" · ")}
            </Typography>
          </>
        )}
        <Box sx={{ mt: 1.5 }}>
          {categories.length ? (
            <Findings summary={result.summary} engine={result.engine} />
          ) : (
            <Box
              sx={{
                p: 2,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
              }}
            >
              <Typography variant="subtitle2">
                No categories in this run
              </Typography>
              <Typography
                variant="body2"
                color="text.secondary"
                sx={{ typography: "m3" }}
              >
                None of the {formatCount(run.sample_size)} sampled matched the
                question. Try a wider window, a different lens, or remove an
                attribute that filters.
              </Typography>
            </Box>
          )}
        </Box>
      </Box>
      {categories.length > 0 && (
        <>
          {/* A before/after report from a change explanation: each
              category's share in either group. */}
          <CompareGroups
            run={run}
            unitPlural={UNITS[run.unit]?.plural || "sessions"}
          />
          <ChangeCards changes={result.changes} />
          <Highlights highlights={result.summary?.highlights} />
          <CategoryTable
            reportId={config.id}
            run={run}
            attributes={run.settings?.attributes || config.attributes}
            focus={focus}
            singleRun={singleRun}
            reportLens={lens || config.lens}
          />
        </>
      )}
      {!inHub && (
        <MethodNote
          run={run}
          config={config}
          open={methodOpen}
          onToggle={() => onMethod((value) => !value)}
        />
      )}
    </Stack>
  );
}

ReportBody.propTypes = {
  config: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  lens: PropTypes.string,
  methodOpen: PropTypes.bool.isRequired,
  onMethod: PropTypes.func.isRequired,
  focus: PropTypes.object,
  singleRun: PropTypes.bool,
};

// A failed run, and what to do next: run it again when another try could
// work, the License settings when the licence is why, nothing to click when
// only the model settings can fix it (its reason says what to change).
function FailedRun({ run, lens, onRerun }) {
  const router = useRouter();
  const { isCloud } = useDeploymentMode();
  const canRun = useCanStartRuns();
  const next = failedRunNext(run, { cloud: isCloud });
  let action = null;
  if (next.rerun)
    action = (
      <Button
        variant="outlined"
        color="inherit"
        size="small"
        onClick={onRerun}
        disabled={!canRun}
      >
        {next.rerun}
      </Button>
    );
  else if (next.license)
    action = (
      <Button
        variant="outlined"
        color="inherit"
        size="small"
        sx={{ whiteSpace: "nowrap" }}
        onClick={() => router.push(paths.dashboard.settings.eeLicenses)}
      >
        License settings
      </Button>
    );
  return (
    <Alert severity={next.stopped ? "info" : "error"} action={action}>
      <Typography variant="subtitle2">
        {next.stopped
          ? "Stopped"
          : runReadAny(run)
            ? "This run failed"
            : "Failed before analysing"}
      </Typography>
      <Typography variant="body2">{runOutcome(run, lens)}</Typography>
      {runFailureReason(run)}
    </Alert>
  );
}

FailedRun.propTypes = {
  run: PropTypes.object.isRequired,
  lens: PropTypes.string,
  onRerun: PropTypes.func.isRequired,
};

export default function ReportPage({
  projectId,
  configId,
  runId,
  categoryId,
  exampleId,
  onSelectRun,
  onView,
  onDeleted,
  onStarted,
  projectPending = false,
}) {
  const queryClient = useQueryClient();
  const canRun = useCanStartRuns();
  const configQuery = useInsightsConfig(configId);
  const config = configQuery.data;
  // Until the report itself reads, its latest run as the list of reports
  // read it: the run is read beside the report, not after it.
  const listed = config
    ? null
    : queryClient
        .getQueryData(insightsKeys.configs(projectId))
        ?.find?.((item) => item?.id === configId);
  const effectiveRunId =
    runId || (config ? config.latest_run?.id : listed?.latest_run?.id);
  const runQuery = useInsightsRun(effectiveRunId);
  const run = runQuery.data;
  const model = useReportModel(
    config,
    run?.status === "completed" ? run : null,
  );
  const [rerun, setRerun] = useState(null); // {rediscover}
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [methodOpen, setMethodOpen] = useState(false);
  const deleting = useCancellable("The report could not be deleted.");
  const { inHub } = useInsightsHub();
  // In the hub, a category picked on the share card is shown in the table
  // below; a row still opens its explorer.
  const [focus, setFocus] = useState(null);

  const openCategory = useCallback(
    (id) => onView({ category: id, example: null }, { push: true }),
    [onView],
  );
  const focusCategory = useCallback((id) => setFocus({ id }), []);
  const pickCategory = inHub ? focusCategory : openCategory;
  const openExample = useCallback(
    (unitId) => onView({ example: unitId }),
    [onView],
  );
  const context = useMemo(
    () => ({
      ...model,
      projectId,
      runId: run?.id,
      unit: run?.unit || config?.unit,
      readOnce: readOnce(run?.result?.engine),
      openCategory,
      // In the hub a category named on the page (a finding's chip, the
      // share card) is focused in the table below, as the design does.
      pickCategory,
      openExample,
    }),
    [
      model,
      projectId,
      run?.id,
      run?.unit,
      run?.result?.engine,
      config?.unit,
      openCategory,
      pickCategory,
      openExample,
    ],
  );

  // A new place (another run, a category, back to the report) starts at the top.
  useEffect(() => {
    document.getElementById("insights-pane")?.scrollTo?.({ top: 0 });
  }, [effectiveRunId, categoryId]);

  const latestRunId = config?.latest_run?.id;
  const configIdForRuns = config?.id;
  const prevLatestRunIdRef = useRef(latestRunId);
  useEffect(() => {
    if (
      prevLatestRunIdRef.current &&
      latestRunId &&
      prevLatestRunIdRef.current !== latestRunId &&
      configIdForRuns
    ) {
      queryClient.invalidateQueries({
        queryKey: ["insights", "run"],
        predicate: (q) => q.state.data?.config_id === configIdForRuns,
      });
    }
    prevLatestRunIdRef.current = latestRunId;
  }, [latestRunId, configIdForRuns, queryClient]);

  // A report not found while the project's reports are still being read may
  // be a deleted project's: the page says that once it knows.
  if (
    configQuery.isLoading ||
    (projectPending && configQuery.isError && projectMissing(configQuery.error))
  )
    return <ReportSkeleton />;
  if (configQuery.isError || !config)
    return (
      <Box sx={{ px: 3, pt: 2.5 }}>
        <ErrorState
          message={insightsErrorMessage(
            configQuery.error,
            "This report could not be loaded. It may have been deleted.",
          )}
          onRetry={() => configQuery.refetch()}
        />
      </Box>
    );

  const lens = run?.settings?.lens || config.lens;
  const active = isRunActive(run?.status);
  const latest = config.latest_run;
  const latestActive = isRunActive(latest?.status);
  const newerRunning = latest && latest.id !== effectiveRunId && latestActive;
  const completed = run?.status === "completed";
  const runs = config.runs || (latest ? [latest] : []);
  const sharedTaxonomy = runs
    .filter((r) => r.status === "completed")
    .sort((a, b) => new Date(a.created_at) - new Date(b.created_at))
    .slice(1)
    .every((r) => r.taxonomy_mode === "classify");
  const singleRun = runs.filter((r) => r.status === "completed").length < 2;
  // In the hub the bar names the run's largest categories and folds the
  // rest into "N more", so Other is only what matched no category.
  const currentSegments = completed
    ? buildSegments(resultTops(model.categories), {
        order: model.order,
        mode: model.mode,
        foldBySize: inHub,
      })
    : [];
  const showExplorer = Boolean(categoryId) && completed;
  // In the hub a pick lands on a table row: a run with no categories has none.
  const canPick = completed && (!inHub || model.categories.length > 0);

  const remove = () =>
    deleting.run(async () => {
      await deleteConfig(config.id);
      forgetConfig(queryClient, config.id);
      queryClient.invalidateQueries({
        queryKey: ["insights", "run"],
        predicate: (q) => q.state.data?.config_id === config.id,
      });
      setConfirmDelete(false);
      onDeleted();
      return true;
    });
  const showDetails = () => {
    setMethodOpen(true);
    setTimeout(
      () =>
        document
          .getElementById("insights-method")
          ?.scrollIntoView?.({ behavior: "smooth", block: "start" }),
      60,
    );
  };

  let body;
  if (!effectiveRunId)
    body = (
      <Alert
        severity="info"
        action={
          <Button
            variant="outlined"
            color="inherit"
            size="small"
            disabled={!canRun}
            onClick={() => setRerun({ rediscover: false })}
          >
            Run it
          </Button>
        }
      >
        This report has not run yet.
      </Alert>
    );
  else if (runQuery.isLoading)
    body = (
      <Stack spacing={1.5}>
        <Skeleton variant="text" width="55%" height={36} />
        {[0, 1, 2].map((i) => (
          <Skeleton key={i} variant="rounded" height={64} />
        ))}
      </Stack>
    );
  else if (runQuery.isError || !run)
    body = (
      <ErrorState
        message={insightsErrorMessage(
          runQuery.error,
          "This run could not be loaded.",
        )}
        onRetry={() => runQuery.refetch()}
      />
    );
  else if (active) body = <RunProgress run={run} />;
  else if (run.status === "failed")
    body = (
      <FailedRun
        run={run}
        lens={lens}
        onRerun={() => setRerun({ rediscover: false })}
      />
    );
  else
    body = (
      <ReportBody
        config={config}
        run={run}
        lens={lens}
        methodOpen={methodOpen}
        onMethod={setMethodOpen}
        focus={inHub ? focus : null}
        singleRun={singleRun}
      />
    );

  return (
    <ReportProvider value={context}>
      <Box sx={{ minHeight: "100%", display: "flex", flexDirection: "column" }}>
        {showExplorer ? (
          <CategoryExplorer
            key={categoryId}
            categoryId={categoryId}
            reportId={config.id}
            reportName={config.name}
            run={run}
            lens={lens}
            reportLens={lens || config.lens}
            // A history entry of its own, as opening the category was: a
            // replace left [report, report] and the browser's Back went
            // nowhere.
            onBack={() =>
              onView({ category: null, example: null }, { push: true })
            }
          />
        ) : (
          <>
            <Box
              sx={{
                flex: 1,
                width: "100%",
                maxWidth: CONTENT_WIDTH,
                mx: "auto",
                px: 3,
                pt: 2.5,
                pb: 4,
              }}
            >
              <ReportHeader
                config={config}
                run={run}
                busy={latestActive}
                onRunNow={() => setRerun({ rediscover: false })}
                onEdit={() => setEditing(true)}
                onRediscover={() => setRerun({ rediscover: true })}
                onDelete={() => setConfirmDelete(true)}
                onDetails={showDetails}
              />
              {newerRunning && (
                <Alert
                  severity="info"
                  sx={{ mt: 2 }}
                  action={
                    <Button
                      variant="outlined"
                      color="inherit"
                      size="small"
                      onClick={() => onSelectRun(latest.id)}
                    >
                      View progress
                    </Button>
                  }
                >
                  A newer run of this report is in progress.
                </Alert>
              )}
              <Box sx={{ mt: 2 }}>
                <TrendCard
                  runs={runs}
                  runId={effectiveRunId}
                  run={run}
                  order={model.order}
                  taxonomy={config.taxonomy}
                  currentSegments={currentSegments}
                  sharedTaxonomy={sharedTaxonomy}
                  onSelectRun={onSelectRun}
                  onCategory={canPick ? pickCategory : undefined}
                  onRunNow={
                    latestActive || !canRun
                      ? undefined
                      : () => setRerun({ rediscover: false })
                  }
                />
              </Box>
              <Box sx={{ mt: 3 }}>{body}</Box>
            </Box>
            {completed && model.categories.length > 0 && (
              <AskPanel key={run.id} run={run} lens={lens} />
            )}
          </>
        )}
      </Box>

      {completed && (
        <ExamplePanel
          open={Boolean(exampleId)}
          unitId={exampleId}
          onClose={() => onView({ example: null })}
        />
      )}
      {editing && (
        <EditDrawer
          open={editing}
          projectId={projectId}
          config={config}
          hasRun={Boolean(run || latest)}
          scopeLabel={
            shownScopeLabel(run?.scope) || shownScopeLabel(latest?.scope)
          }
          sampled={run?.sample_size ?? latest?.sample_size}
          onClose={() => setEditing(false)}
          onRunNow={() => {
            setEditing(false);
            setRerun({ rediscover: false });
          }}
        />
      )}
      <RerunDialog
        open={Boolean(rerun)}
        projectId={projectId}
        config={config}
        initialRediscover={rerun?.rediscover}
        onClose={() => setRerun(null)}
        onStarted={(cid, rid) => {
          setRerun(null);
          onStarted(cid, rid);
        }}
      />
      <ConfirmDialog
        open={confirmDelete}
        onClose={() => setConfirmDelete(false)}
        title="Delete this report?"
        content={
          <Stack spacing={1}>
            <Typography variant="body2">
              “{config.name}” and all{" "}
              {formatCount(config.run_count ?? runs.length)} of its runs
              will be deleted. This can&apos;t be undone.
            </Typography>
            {deleting.state.status === "error" && (
              <Alert severity="error">{deleting.state.error}</Alert>
            )}
          </Stack>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={remove}
            disabled={deleting.state.status === "busy"}
          >
            Delete
          </Button>
        }
      />
    </ReportProvider>
  );
}

ReportPage.propTypes = {
  projectId: PropTypes.string.isRequired,
  configId: PropTypes.string.isRequired,
  runId: PropTypes.string,
  categoryId: PropTypes.string,
  exampleId: PropTypes.string,
  onSelectRun: PropTypes.func.isRequired,
  onView: PropTypes.func.isRequired,
  onDeleted: PropTypes.func.isRequired,
  onStarted: PropTypes.func.isRequired,
  projectPending: PropTypes.bool,
};
