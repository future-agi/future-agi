import PropTypes from "prop-types";
import { useEffect, useId, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import {
  Alert,
  AlertTitle,
  Box,
  Button,
  Collapse,
  Link,
  MenuItem,
  Select,
  Stack,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";

import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import {
  fixErrorOf,
  fixLaunchOptionsKey,
  useFixLaunchOptions,
  useLaunchFix,
} from "src/api/simulate-environments/fixRuns";

import SideDrawer from "../../components/SideDrawer";
import { ChipsInput, LaunchBudget, LaunchGuards, Row } from "./LaunchLimits";
import MayChangeRow from "./MayChangeRow";
import ScenarioPicker from "./ScenarioPicker";
import {
  NO_MODELS_NOTE,
  UNMEASURED_NOTE,
  UNTRACED_NOTE,
  addCasesMessage,
  approvedModelsOf,
  blockerOf,
  costLimitOf,
  excludedWithoutSubGoalNote,
  heldBackNote,
  initialAllowedModels,
  isTraced,
  callsUnmeasured,
  seesModels,
  seenModelsOf,
  tracesUnreadable,
  guardsError,
  isBelowScenariosMin,
  launchBlockNotice,
  launchError,
  modelKeyOf,
  mustPassSummaryLine,
  reviewSentence,
  scenariosSummaryLine,
  testSplitKeys,
  variationsNote,
} from "./launchFormView";
import {
  HELD_BACK_PENDING,
  blockerAction,
  blockerHint,
  heldBackOf,
  shipHeadline,
} from "./epochBlockers";

const LAUNCH_NOTE =
  "A winner comes back for you to review. Nothing changes until you ship it.";

// The setup's frame: a fixed header and footer, the form between them scrolls.
// Run Epoch and the Epochs page's New epoch share it, so New epoch's agent field
// stays in place when the form appears under it.
export function SetupFrame({ titleId, title, subtitle, footer, children }) {
  return (
    <Stack
      role="dialog"
      aria-labelledby={titleId}
      sx={{ height: "100%", minHeight: 0 }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        sx={{
          px: 2.5,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Box flex={1} minWidth={0} sx={{ pr: 4 }}>
          <Typography id={titleId} sx={{ typography: "s1", fontWeight: 600 }}>
            {title}
          </Typography>
          {subtitle ? (
            <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
              {subtitle}
            </Typography>
          ) : null}
        </Box>
      </Stack>

      <Box sx={{ px: 2.5, py: 2, overflowY: "auto", flex: 1, minHeight: 0 }}>
        {children}
      </Box>

      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{
          px: 2.5,
          py: 2,
          borderTop: "1px solid",
          borderColor: "divider",
        }}
      >
        {footer}
      </Stack>
    </Stack>
  );
}

SetupFrame.propTypes = {
  titleId: PropTypes.string.isRequired,
  title: PropTypes.node.isRequired,
  subtitle: PropTypes.node,
  footer: PropTypes.node,
  children: PropTypes.node,
};

// The footer's note, then any next step, Cancel, and the one primary action.
export function SetupFooter({ note, before, onCancel, children }) {
  return (
    <>
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          flex: 1,
        }}
      >
        {note}
      </Typography>
      {before}
      <Button size="small" onClick={onCancel} sx={{ color: "text.secondary" }}>
        Cancel
      </Button>
      {children}
    </>
  );
}

SetupFooter.propTypes = {
  note: PropTypes.node,
  before: PropTypes.node,
  onCancel: PropTypes.func.isRequired,
  children: PropTypes.node,
};

export const RunEpochButton = (props) => (
  <Button
    size="small"
    variant="contained"
    color="primary"
    startIcon={<Iconify icon="solar:play-bold" width={16} />}
    {...props}
  >
    Run Epoch
  </Button>
);

// Screen 1 of Fix my agent v0: one read (launch-options) prefills it, one
// write (launch) starts it. The user decides the cases to fix and protect, the
// parts that may change and the limit; everything else is shown, not asked.
// ``initialTargets`` (Run Epoch) picks the cases to fix instead of the
// suggested ones. ``lead`` sits above the form in every state (New epoch's
// agent field), in the same place, so it keeps its focus as the form appears;
// ``idle`` ({ body, action }) stands in for the form while there is no run to
// set up. ``navigateState`` goes with every move this setup makes.
// Sized like the launch form's other selects (LaunchLimits).
const PROPOSER_SELECT_SX = {
  height: 34,
  width: 280,
  typography: "s2",
  "& .MuiSelect-select": { typography: "s2", py: 0.75 },
};

export function LaunchFixSetup({
  open,
  onClose,
  envId,
  sourceRunId,
  initialTargets,
  initialNote,
  diagnosisUnavailable,
  title,
  subtitle,
  lead,
  idle,
  navigateState,
}) {
  const navigate = useNavigate();
  const go = (to) => {
    if (navigateState) navigate(to, { state: navigateState });
    else navigate(to);
  };
  const leadBox = lead ? <Box sx={{ mb: 2.5 }}>{lead}</Box> : null;
  const queryClient = useQueryClient();
  const { options, error: optionsError } = useFixLaunchOptions(sourceRunId, {
    enabled: open,
  });
  const launch = useLaunchFix(envId);
  const [targets, setTargets] = useState([]);
  const [protectedKeys, setProtectedKeys] = useState([]);
  const [surfaces, setSurfaces] = useState([]);
  const [locked, setLocked] = useState([]);
  const [budget, setBudget] = useState(0);
  const [minutes, setMinutes] = useState(0);
  const [models, setModels] = useState([]);
  const [proposerModel, setProposerModel] = useState("");
  const [latencyMargin, setLatencyMargin] = useState(0);
  const [costMargin, setCostMargin] = useState(0);
  const [costLimit, setCostLimit] = useState("");
  const [picking, setPicking] = useState(false);
  const [confirmingAddCases, setConfirmingAddCases] = useState(false);
  const [more, setMore] = useState(false);
  const casesId = useId();
  const moreId = useId();

  const seededRun = useRef(null);
  useEffect(() => {
    if (!open || !options) {
      if (!open || seededRun.current !== sourceRunId) seededRun.current = null;
      return;
    }
    if (seededRun.current !== sourceRunId) {
      seededRun.current = sourceRunId;
      setPicking(false);
      setTargets(
        initialTargets?.length
          ? initialTargets
          : options.suggested.target_scenario_keys,
      );
      setProtectedKeys(options.suggested.protected_scenario_keys);
      setSurfaces(options.defaults.surfaces);
      setLocked(options.defaults.locked_paths ?? []);
      setBudget(options.defaults.budget_credits);
      setMinutes(options.defaults.max_minutes);
      setModels(initialAllowedModels(options));
      setProposerModel("");
      // `?? 0` (No increase) only covers a backend older than dev, which leaves the
      // margin defaults out; remove once every environment runs current dev.
      setLatencyMargin(options.defaults.reply_latency_margin_pct ?? 0);
      setCostMargin(options.defaults.cost_margin_pct ?? 0);
      setCostLimit("");
      return;
    }
    // Reconcile against refreshed options (for example after Edit agent rules)
    // so stale cached rules can never widen surfaces, locks, or models on submit.
    const allowedIds = new Set(
      options.surfaces.filter((s) => s.allowed).map((s) => s.id),
    );
    setSurfaces((prev) => {
      const kept = prev.filter((id) => allowedIds.has(id));
      if (kept.length) return kept;
      return options.defaults.surfaces.filter((id) => allowedIds.has(id));
    });
    const requiredLocks = options.defaults.locked_paths ?? [];
    if (requiredLocks.length) {
      setLocked((prev) => [...new Set([...requiredLocks, ...prev])]);
    }
    const freshMode = options.agent_constraints?.model?.mode ?? null;
    const freshApproved = approvedModelsOf(options);
    const freshSeen = seenModelsOf(options);
    if (freshMode === "locked") {
      setModels(initialAllowedModels(options));
    } else if (Array.isArray(freshApproved)) {
      const permitted = new Set([
        ...freshSeen.map(modelKeyOf),
        ...freshApproved.map(modelKeyOf),
      ]);
      setModels((prev) => {
        const kept = prev.filter((name) => permitted.has(modelKeyOf(name)));
        return kept.length ? kept : initialAllowedModels(options);
      });
    }
  }, [options, open, initialTargets, sourceRunId]);

  if (!options) {
    const loadNote = optionsError ? (
      <Typography sx={{ typography: "s2", flex: 1 }}>
        {fixErrorOf(optionsError).message ||
          "Could not load this run to improve it."}
      </Typography>
    ) : (
      <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
        Loading the run…
      </Typography>
    );
    if (lead) {
      // No run yet: the caller's own state; else the run is loading or failed.
      const waiting = !sourceRunId && idle;
      return (
        <SetupFrame
          titleId="launch-fix-title"
          title={title ?? "Run Epoch"}
          subtitle={subtitle}
          footer={
            <SetupFooter onCancel={onClose}>
              {waiting ? idle.action : <RunEpochButton disabled />}
            </SetupFooter>
          }
        >
          {leadBox}
          {waiting ? idle.body : loadNote}
        </SetupFrame>
      );
    }
    return optionsError ? (
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{ p: 3, pr: 6 }}
      >
        {loadNote}
      </Stack>
    ) : (
      <Box sx={{ p: 3 }}>{loadNote}</Box>
    );
  }

  const { agent, environment, limits } = options;
  const targetSet = new Set(targets);
  const showOpeningNote =
    !initialTargets ||
    (targetSet.size === initialTargets.length &&
      initialTargets.every((key) => targetSet.has(key)));
  const lockable = seesModels(options);
  const seenModels = seenModelsOf(options);
  const agentLockedPaths = options.defaults.locked_paths ?? [];
  const agentModelMode = options.agent_constraints?.model?.mode ?? null;
  const approvedModels = approvedModelsOf(options);
  const agentLocksModel = lockable && agentModelMode === "locked";
  const error = launchError({
    targets,
    protectedKeys,
    surfaces,
    hasAllowedSurfaces: options.surfaces.some((s) => s.allowed),
    limits,
    models,
    seenModels,
    approvedModels,
    costLimit,
    testKeys: testSplitKeys(options),
  });
  // A wrong model lock or cost limit keeps More settings open, where it's fixed.
  const guardError = guardsError({
    models,
    seenModels,
    approvedModels,
    costLimit,
  });
  const moreOpen = more || !!guardError;
  const blocker = blockerOf(options, targets.length);
  const blockedReason = blocker
    ? [blocker.message, blockerHint(blocker.code)].filter(Boolean).join(" ")
    : null;
  const next = blocker ? blockerAction(blocker.code, envId, blocker) : null;
  const variations = variationsNote(targets.length, limits, agent?.kind);
  const addCases = addCasesMessage(options);
  const heldBack = heldBackOf(options, targets);
  const nameOf = (key) =>
    options.scenarios.find((one) => one.key === key)?.name || key;
  const ship = options.ship;
  const shipAction = ship?.blocked
    ? blockerAction(ship.blocked.code, envId)
    : null;
  const shipsAs = ship ? (
    <Row k="Ships as">
      <Typography sx={{ typography: "s2" }}>{shipHeadline(ship)}</Typography>
      {ship.blocked ? (
        <Stack
          direction="row"
          alignItems="baseline"
          spacing={1}
          data-testid="epoch-ship-blocked"
        >
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {ship.blocked.message}
          </Typography>
          {shipAction ? (
            <Link
              component={RouterLink}
              href={shipAction.href}
              underline="hover"
              sx={{ typography: "s3", whiteSpace: "nowrap" }}
            >
              {shipAction.label}
            </Link>
          ) : null}
        </Stack>
      ) : null}
    </Row>
  ) : null;
  const sourceRun = options.source_run;
  const excludedNote = excludedWithoutSubGoalNote(
    options.excluded_without_sub_goal_count,
  );
  const lockNote = heldBackNote(options);
  const mustPassLine = mustPassSummaryLine(
    options.must_pass_summary,
    protectedKeys.length,
  );
  const fixableScenarios = options.scenarios.filter(
    (s) => s.failing_sub_goals.length > 0,
  );
  const tooFewTargets = isBelowScenariosMin(targets.length, limits);
  const blockNotice = launchBlockNotice({
    blockedReason,
    error,
    targets,
    fixableScenarios,
    limits,
    testKeys: testSplitKeys(options),
    excludedWithoutSubGoalCount: options.excluded_without_sub_goal_count ?? 0,
  });
  const scenariosSummary = scenariosSummaryLine(
    targets.length,
    protectedKeys.length,
    limits,
    heldBack,
  );
  let footerNote = LAUNCH_NOTE;
  if (blockNotice) {
    footerNote = next ? null : "Resolve the issue above to run Epoch.";
  }
  const startDisabled = !!blockedReason || !!error || launch.isPending;
  // No agent when neither the run nor its environment has an agent version: the
  // refusal says what to do, and there is no version to name.
  const agentName = agent?.name ?? "this agent";
  const agentLine = agent
    ? [`${agent.name} · agent v${agent.version_number}`, agent.ref]
        .filter(Boolean)
        .join(" · ")
    : null;
  const identity =
    agentLine == null || environment.version == null
      ? agentLine
      : `${agentLine} × environment v${environment.version}`;

  const start = async () => {
    try {
      const fix = await launch.mutateAsync({
        source_run_id: sourceRunId,
        target_scenario_keys: targets,
        protected_scenario_keys: protectedKeys,
        surfaces,
        locked_paths: locked,
        budget_credits: budget,
        max_minutes: minutes,
        // A form that saw no model leaves the default to the platform.
        ...(lockable ? { allowed_models: models } : {}),
        ...(proposerModel ? { proposer_model: proposerModel } : {}),
        reply_latency_margin_pct: latencyMargin,
        cost_margin_pct: costMargin,
        cost_limit_usd: costLimitOf(costLimit),
        // On by default; the epoch's own header turns it off.
        notify_me: true,
      });
      onClose();
      go(paths.dashboard.simulate.environments.improvement(envId, fix.id));
    } catch (e) {
      const failure = fixErrorOf(e);
      // Another epoch started here first: read the options again, so the form
      // says so and offers it.
      if (failure.code === "fix_run_active") {
        queryClient.invalidateQueries({
          queryKey: fixLaunchOptionsKey(sourceRunId),
        });
      }
      enqueueSnackbar(failure.message || "Could not start the epoch", {
        variant: "error",
      });
    }
  };

  return (
    <SetupFrame
      titleId="launch-fix-title"
      title={title ?? `Run Epoch on ${agentName}`}
      subtitle={
        subtitle ??
        `Searches for a better ${agentName}, scored by this environment`
      }
      footer={
        <SetupFooter
          note={
            addCases && !blockedReason && targets.length > 0 ? (
              <>
                {footerNote}
                {/* With too few in the run and any picked, the error is the case minimum. */}{" "}
                <Link
                  component="button"
                  type="button"
                  underline="always"
                  onClick={() => setConfirmingAddCases(true)}
                  sx={{
                    typography: "s3",
                    color: "text.primary",
                    fontWeight: 600,
                    verticalAlign: "baseline",
                  }}
                >
                  Add cases with the builder
                </Link>
              </>
            ) : (
              footerNote
            )
          }
          onCancel={onClose}
          before={
            next ? (
              <Button
                size="small"
                variant="outlined"
                onClick={() => {
                  onClose();
                  go(next.href);
                }}
                data-testid="epoch-blocker-action"
              >
                {next.label}
              </Button>
            ) : null
          }
        >
          <RunEpochButton disabled={startDisabled} onClick={start} />
        </SetupFooter>
      }
    >
      {leadBox}
      {blockNotice ? (
        <Alert
          severity="warning"
          role="status"
          data-testid="epoch-launch-blocked"
          sx={{ mb: 1.5 }}
        >
          <AlertTitle>{blockNotice.title}</AlertTitle>
          <Typography sx={{ typography: "s2", color: "inherit" }}>
            {blockNotice.message}
          </Typography>
          {blockNotice.hint ? (
            <Typography sx={{ typography: "s2", color: "inherit", mt: 0.5 }}>
              {blockNotice.hint}
            </Typography>
          ) : null}
        </Alert>
      ) : (
        <Typography sx={{ typography: "s2", mb: 1.5 }}>
          {reviewSentence({
            targets: targets.length,
            protectedCount: protectedKeys.length,
            surfaces,
            all: options.surfaces,
            budget,
            minutes,
          })}
        </Typography>
      )}
      {diagnosisUnavailable && (
        <Typography sx={{ typography: "s2", color: "text.secondary", mb: 1.5 }}>
          {blockNotice
            ? "No completed diagnosis is available for this run."
            : "No completed diagnosis is available for this run. You can still start an epoch."}
        </Typography>
      )}
      {/* The decisions; the rest waits under More settings. */}
      <Box>
        <Row k="Runs in">
          <Typography sx={{ typography: "s2" }}>
            {sourceRun?.number == null
              ? environment.name
              : `${environment.name} · from Run ${sourceRun.number}`}
          </Typography>
        </Row>
        <Row k="Scenarios">
          <Stack
            direction="row"
            alignItems="baseline"
            flexWrap="wrap"
            columnGap={1}
          >
            <Typography sx={{ typography: "s2" }}>
              {scenariosSummary}
            </Typography>
            <Link
              component="button"
              type="button"
              underline="hover"
              onClick={() => setPicking((v) => !v)}
              aria-expanded={picking}
              aria-controls={casesId}
              sx={{ typography: "s2" }}
            >
              {picking ? "Hide cases" : "Choose cases"}
            </Link>
          </Stack>
          {mustPassLine ? (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
              data-testid="epoch-must-pass-summary"
            >
              {mustPassLine}
            </Typography>
          ) : null}
          {excludedNote ? (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
              data-testid="epoch-excluded-without-subgoal-note"
            >
              {excludedNote}
            </Typography>
          ) : null}
          {!tooFewTargets && heldBack.pending && targets.length ? (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
              data-testid="epoch-held-back"
            >
              {HELD_BACK_PENDING[heldBack.pending]}
            </Typography>
          ) : null}
          {lockNote ? (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.5 }}
              data-testid="epoch-held-back-note"
            >
              {lockNote}
            </Typography>
          ) : null}
          {initialNote && showOpeningNote ? (
            <Typography
              sx={{ typography: "s2", color: "text.secondary" }}
              data-testid="epoch-targets-note"
            >
              {initialNote}
            </Typography>
          ) : null}
          {variations && (
            <Alert
              severity="warning"
              data-testid="epoch-variations-warning"
              sx={{ mt: 1 }}
            >
              <AlertTitle>
                {`Writes variations first (below ${limits.cases_min} failing scenarios)`}
              </AlertTitle>
              <Typography sx={{ typography: "s2", color: "inherit" }}>
                {variations}
              </Typography>
            </Alert>
          )}
          {picking && (
            <Box id={casesId}>
              {/* The held-back cases by name, where the cases are chosen. */}
              {heldBack.keys?.length ? (
                <Typography
                  sx={{ typography: "s3", color: "text.secondary", mt: 1 }}
                  data-testid="epoch-held-back"
                >
                  {`Held back to prove it: ${heldBack.keys.map(nameOf).join(", ")}.`}
                </Typography>
              ) : null}
              <ScenarioPicker
                options={options}
                targets={targets}
                protectedKeys={protectedKeys}
                onTargets={setTargets}
                onProtected={setProtectedKeys}
              />
            </Box>
          )}
        </Row>
        <MayChangeRow
          surfaces={options.surfaces}
          value={surfaces}
          onChange={setSurfaces}
          modelMode={agentModelMode ?? "locked"}
          agentId={agent?.id ?? null}
          onEditAgentRules={onClose}
        />
        {/* A winner that can't ship yet needs the person now, not under More. */}
        {ship?.blocked ? shipsAs : null}
        <LaunchBudget
          limits={limits}
          budget={budget}
          onBudget={setBudget}
          minutes={minutes}
          onMinutes={setMinutes}
        />
      </Box>
      <Button
        size="small"
        color="inherit"
        onClick={() => setMore(!moreOpen)}
        aria-expanded={moreOpen}
        aria-controls={moreId}
        endIcon={
          <Iconify
            icon={
              moreOpen
                ? "solar:alt-arrow-up-linear"
                : "solar:alt-arrow-down-linear"
            }
            width={16}
          />
        }
        sx={{ typography: "s2", mt: 1.5, ml: -1, color: "text.secondary" }}
      >
        More settings
      </Button>
      <Collapse in={moreOpen}>
        <Box id={moreId} sx={{ pt: 1 }} data-testid="epoch-more-settings">
          {identity ? (
            <Row k="Agent">
              <Typography sx={{ typography: "s2" }}>{identity}</Typography>
            </Row>
          ) : null}
          {ship && !ship.blocked ? shipsAs : null}
          {Array.isArray(options.engine_models) &&
          options.engine_models.length > 0 ? (
            <Row k="Proposer model" center>
              <Select
                size="small"
                value={proposerModel}
                displayEmpty
                onChange={(e) => setProposerModel(e.target.value)}
                sx={PROPOSER_SELECT_SX}
                inputProps={{ "aria-label": "Proposer model" }}
              >
                <MenuItem value="" sx={{ typography: "s2" }}>
                  Automatic
                </MenuItem>
                {options.engine_models.map((name) => (
                  <MenuItem key={name} value={name} sx={{ typography: "s2" }}>
                    {name}
                  </MenuItem>
                ))}
              </Select>
            </Row>
          ) : null}
          <Row k="Locked files" center>
            <ChipsInput
              values={locked}
              lockedValues={agentLockedPaths}
              onChange={setLocked}
              label="Add a locked file"
              placeholder="Files or globs it must never edit, like prompts/*.md. Press Enter to add each."
              testId="locked-files"
            />
          </Row>
          <LaunchGuards
            modelsNote={
              agentLocksModel
                ? `Locked to ${seenModels.join(", ")} by this agent's Constraints.`
                : lockable
                  ? null
                  : tracesUnreadable(options)
                    ? options.blocked.message
                    : callsUnmeasured(options)
                      ? UNMEASURED_NOTE
                      : isTraced(options)
                        ? NO_MODELS_NOTE
                        : UNTRACED_NOTE
            }
            models={models}
            onModels={setModels}
            latencyMargin={latencyMargin}
            onLatencyMargin={setLatencyMargin}
            costMargin={costMargin}
            onCostMargin={setCostMargin}
            costLimit={costLimit}
            onCostLimit={setCostLimit}
          />
        </Box>
      </Collapse>
      <ConfirmDialog
        open={confirmingAddCases}
        onClose={() => setConfirmingAddCases(false)}
        title="Add cases in the builder?"
        content={
          <Typography component="span" sx={{ typography: "s1" }}>
            You&apos;ll leave this page, and your choices here won&apos;t be
            kept. Once the builder adds cases, save them, run the environment
            again, then improve from the new run.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            onClick={() => {
              onClose();
              // The workspace pins it in the builder chat, for the user to send.
              navigate(
                `${paths.dashboard.simulate.environments.detail(envId)}?tab=scenarios`,
                { state: { ...navigateState, builderMessage: addCases } },
              );
            }}
          >
            Open the builder
          </Button>
        }
      />
    </SetupFrame>
  );
}

LaunchFixSetup.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  // Unset only while ``idle`` stands in: there is no run to set up yet.
  envId: PropTypes.string,
  sourceRunId: PropTypes.string,
  initialTargets: PropTypes.arrayOf(PropTypes.string),
  initialNote: PropTypes.string,
  diagnosisUnavailable: PropTypes.bool,
  title: PropTypes.node,
  subtitle: PropTypes.node,
  lead: PropTypes.node,
  idle: PropTypes.shape({ body: PropTypes.node, action: PropTypes.node }),
  navigateState: PropTypes.object,
};

// Run Epoch from a run: the setup in its own drawer.
export default function LaunchFixDialog(props) {
  const { open, onClose } = props;
  return (
    <SideDrawer open={open} onClose={onClose} width={640}>
      <LaunchFixSetup {...props} />
    </SideDrawer>
  );
}

LaunchFixDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  envId: PropTypes.string.isRequired,
  sourceRunId: PropTypes.string,
  initialTargets: PropTypes.arrayOf(PropTypes.string),
  initialNote: PropTypes.string,
  diagnosisUnavailable: PropTypes.bool,
};
