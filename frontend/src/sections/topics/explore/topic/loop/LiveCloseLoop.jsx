import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useErrorFeedStore } from "src/pages/dashboard/error-feed/store";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { CLOSE_LOOP_ID } from "../CloseLoop";
import DatasetStep from "./DatasetStep";
import EvalStep from "./EvalStep";
import { LoopStep } from "./LoopParts";
import RouteStep from "./RouteStep";
import SimulateStep from "./SimulateStep";
import WatchStep from "./WatchStep";
import { useLiveRead } from "../../live/liveApi";
import { topicListName } from "../../topicSessionsLink";
import { useTopicDataset, useTopicEvalTask } from "./loopApi";
import {
  COUNT_KIND,
  STEP_ACTIONS,
  STEP_IDS,
  TRACKED_STEPS,
  fixLine,
  fixTip,
  goalLine,
  goalTip,
  planTip,
  stepNumbers,
} from "./loopModel";
import { useLoopSteps } from "./useLoopSteps";

// Close the loop on a live topic page (topic.js:1490-1525): "61% → goal
// 90% · fix 84%", "N/4 done" and four steps done in any order: Create eval
// (Cheaper model on a well-served, high-volume request), Build dataset,
// Simulate fix and Watch after release. Each step shows what it creates
// before it creates it, then a toast leads to what it made, with Undo. A
// step is done when what it made exists: the eval's live task, the
// dataset, Simulate's finished run with a winning fix, the alert. On the
// falls-short lens a line says how many logged an error, with Error Feed,
// or why there is nothing there. Which steps show is `useLoopSteps`'s.

// The address actions that open a step's drawer, and leave with it.
const DRAWER_ACTIONS = new Set(["simulate", "watch", "eval"]);
const OPENS = new Set(["simulate", "eval"]);
const FLASH_MS = 1200;
const WATCH_KINDS = new Set(["measure_below", "measure_above"]);

/** The rate now, as the page reads it: resolved of all, or none. */
function resolutionOf(topic) {
  const resolved = topic.outcomes?.resolved;
  return Number.isFinite(resolved) && topic.sessions > 0
    ? resolved / topic.sessions
    : null;
}

export default function LiveCloseLoop({
  projectId,
  topic,
  lens,
  unit = "sessions",
  units = { one: "session", many: "sessions" },
  window,
  goal = null,
  goalWhy = null,
  behind,
  countGoal = null,
  route = null,
  errors = null,
  errorsLink = null,
  silent = false,
  alert = null,
  basic = false,
  askDenied = false,
  onAsk,
}) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const card = useRef(null);
  const filtered = Boolean(window?.filters?.length);
  const [active, setActive] = useState(() =>
    OPENS.has(params.get("action")) ? params.get("action") : null,
  );
  const [flash, setFlash] = useState(null);
  const loop = useLoopSteps({
    projectId,
    route,
    unit,
    askDenied,
    canAsk: Boolean(onAsk),
  });
  const { steps, environments, simulate, evalSaves, evalShown, canRun } = loop;
  // Check in Ask (step 1 on a project that counts runs) and Cheaper model
  // hand off: neither is numbered nor counted.
  const tracked = steps.filter(
    (id) => TRACKED_STEPS.has(id) && (id !== STEP_IDS.eval || evalSaves),
  );
  const numbers = stepNumbers(tracked);
  const stepKey = steps.join(",");
  // What Simulate found when it tried this topic's fix: its newest run with
  // a winning change, "fix 84%" beside the goal.
  const simulations = useLiveRead(
    "simulations",
    { project_id: projectId, lens },
    canRun && !basic && simulate,
  );
  const simulation =
    (simulations.data?.results ?? []).find(
      (result) => result?.topic_id === topic.id,
    ) ?? null;
  const fix = basic ? null : fixLine(simulation);
  const evalTask = useTopicEvalTask({
    projectId,
    name: topic.name,
    enabled: canRun && evalShown && evalSaves,
  });
  const dataset = useTopicDataset({
    projectId,
    name: topic.name,
    enabled: canRun,
  });
  const now = basic ? null : resolutionOf(topic);
  const line = basic
    ? null
    : goalLine({
        now,
        goal,
        goalWhy,
        countGoal: lens === "short" ? countGoal : null,
        route,
      });
  const target = basic ? "error_share" : "resolution_rate";
  // On the falls-short lens the goal counts units a day, and so does the
  // alert Watch after release saves.
  const watchCount =
    !basic && lens === "short" && Number.isFinite(countGoal?.goal);
  const ours = watchCount
    ? alert?.kind === COUNT_KIND
    : alert?.measure === target && WATCH_KINDS.has(alert?.kind);
  const watching = !filtered && ours && alert?.status === "on";
  const done = {
    [STEP_IDS.eval]: Boolean(evalTask.data),
    [STEP_IDS.dataset]: Boolean(dataset.data),
    [STEP_IDS.simulate]: Boolean(simulation),
    [STEP_IDS.watch]: watching,
  };
  const nDone = tracked.filter((id) => done[id]).length;

  useEffect(() => {
    const action = params.get("action");
    if (!action) return undefined;
    if (action === "fix" || action === "watch" || STEP_ACTIONS.has(action)) {
      card.current?.scrollIntoView?.({ block: "center" });
      card.current?.focus?.({ preventScroll: true });
    }
    // Alert me, Edit alert and the Alert on chip ask for the Watch drawer
    // by address, whenever they are used; an alert watches the whole topic,
    // so not with filters on.
    if (action === "watch" && !filtered && canRun) setActive("watch");
    const shown = stepKey.split(",").includes(action);
    if (OPENS.has(action) && shown) setActive(action);
    // A step Explore or the overview sent the page here for is outlined.
    if (!STEP_ACTIONS.has(action) || !shown) return undefined;
    setFlash(action);
    const timer = setTimeout(() => setFlash(null), FLASH_MS);
    return () => clearTimeout(timer);
  }, [params, filtered, canRun, stepKey]);

  if (!canRun) return null;

  // A drawer leaves the address it was opened by, so moving on (opening a
  // conversation, a new time range) never opens it again.
  const leaveAction = () => {
    if (!DRAWER_ACTIONS.has(params.get("action"))) return;
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete("action");
        // The eval's seeded "Passes when" goes with the step that read it.
        next.delete("passes");
        return next;
      },
      { replace: true },
    );
  };
  const open = (id) => () => setActive(id);
  const close = () => {
    setActive(null);
    leaveAction();
  };
  const openErrorFeed = () => {
    useErrorFeedStore.getState().setSelectedProject?.(projectId);
    navigate(paths.dashboard.errorFeed.root);
  };
  const watchable = !filtered;
  // A silent failure explains itself: the few errors its rule allows (2%)
  // are not the story.
  const showErrors = lens === "short" && errors > 0 && !silent;
  const listName = topicListName(unit);
  const showSilent =
    !showErrors && (silent || (lens === "short" && errors === 0));

  const stepOf = (id) => {
    const n = numbers[id] ?? null;
    const props = {
      projectId,
      topic,
      units,
      n,
      open: active === id,
      onOpen: open(id),
      onClose: close,
      flash: flash === id,
    };
    if (id === STEP_IDS.route)
      return (
        <RouteStep
          {...props}
          route={route}
          watchStep={numbers[STEP_IDS.watch] ?? null}
        />
      );
    if (id === STEP_IDS.eval && !evalSaves)
      return (
        <LoopStep
          n={n}
          icon="solar:chat-round-line-linear"
          title="Check in Ask"
          meta="Opens in Ask"
          tip={`Asks a yes/no question of this topic's ${units.many} in Ask. Keep answering there saves it as an eval.`}
          onClick={onAsk}
          flash={flash === id}
        />
      );
    if (id === STEP_IDS.eval)
      return (
        <EvalStep {...props} lens={lens} window={window} task={evalTask} />
      );
    if (id === STEP_IDS.dataset)
      return (
        <DatasetStep {...props} window={window} unit={unit} dataset={dataset} />
      );
    if (id === STEP_IDS.simulate)
      return (
        <SimulateStep
          {...props}
          window={window}
          unit={unit}
          now={now ?? undefined}
          goal={goal ?? undefined}
          behind={behind}
          basic={basic}
          result={simulation}
        />
      );
    return (
      <WatchStep
        {...props}
        lens={lens}
        basic={basic}
        now={now ?? undefined}
        // On a route the plan's guard is what Watch after release keeps.
        goal={(route ? route.guard : goal) ?? undefined}
        behind={route ? undefined : behind}
        countGoal={watchCount ? countGoal : null}
        alert={alert}
        filtered={filtered}
      />
    );
  };

  return (
    <Stack
      component="section"
      aria-label="Close the loop"
      id={CLOSE_LOOP_ID}
      ref={card}
      tabIndex={-1}
      spacing={1.5}
      sx={{
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        outline: "none",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={1}
        rowGap={0.5}
      >
        <Typography variant="m3" component="h3" fontWeight={600}>
          Close the loop
        </Typography>
        <Tooltip
          arrow
          describeChild
          title={planTip({
            name: topic.name,
            line,
            route,
            silent,
            steps: steps.length,
            watchStep: numbers[STEP_IDS.watch],
          })}
        >
          <Box
            component="span"
            role="img"
            tabIndex={0}
            aria-label="About the fix plan"
            sx={{ display: "inline-flex", color: "text.secondary" }}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </Box>
        </Tooltip>
        {line && (
          <Typography
            variant="s1"
            color="text.secondary"
            data-testid="close-loop-goal"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {line.value} →{" "}
            <Tooltip arrow describeChild title={goalTip(line)}>
              {watchable ? (
                <Link
                  component="button"
                  type="button"
                  variant="s1"
                  fontWeight={600}
                  color="text.primary"
                  underline="hover"
                  onClick={open(STEP_IDS.watch)}
                  sx={{ verticalAlign: "baseline" }}
                >
                  goal {line.goal}
                </Link>
              ) : (
                <Box component="span" sx={{ fontWeight: 600 }}>
                  goal {line.goal}
                </Box>
              )}
            </Tooltip>
            {fix && (
              <Tooltip
                arrow
                describeChild
                title={fixTip(simulation, units.many)}
              >
                <Box
                  component="span"
                  tabIndex={0}
                  data-testid="close-loop-fix"
                  sx={{ color: "status.success.fg", fontWeight: 600 }}
                >
                  {` · ${fix}`}
                </Box>
              </Tooltip>
            )}
          </Typography>
        )}
        <Box sx={{ flex: 1 }} />
        <Tooltip
          arrow
          describeChild
          title={
            tracked.length < steps.length
              ? "Done when what a step made exists: the eval, the dataset, Simulate's run, the alert. Routing rules live in Gateway and Ask keeps its runs, so those hand-offs carry no number and are not counted."
              : "Done when what a step made exists: the eval, the dataset, Simulate's run, the alert."
          }
        >
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {`${nDone}/${tracked.length} done`}
          </Typography>
        </Tooltip>
      </Stack>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "minmax(0,1fr)",
            sm: "repeat(2,minmax(0,1fr))",
            lg: `repeat(${steps.length},minmax(0,1fr))`,
          },
          gap: 1,
          mx: -1.25,
        }}
      >
        {steps.map((id) => (
          <React.Fragment key={id}>{stepOf(id)}</React.Fragment>
        ))}
      </Box>
      {/* Simulate fix was asked for (the explainer's Test in Simulate)
          where nothing can replay the cases: say what to set up. */}
      {params.get("action") === "simulate" &&
        environments.isSuccess &&
        !simulate && (
          <Alert
            severity="info"
            data-testid="close-loop-no-environment"
            action={
              <Button
                color="inherit"
                size="small"
                onClick={() =>
                  navigate(paths.dashboard.simulate.environments.root)
                }
              >
                Open Simulate
              </Button>
            }
          >
            {`Simulate fix needs an environment that can replay this topic's ${units.many}, and this project has none yet. Build one in Simulate › Environments.`}
          </Alert>
        )}
      {showErrors && (
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          data-testid="close-loop-errors"
        >
          <Iconify
            icon="solar:bug-linear"
            width={13}
            sx={{ color: "text.secondary" }}
          />
          <Typography
            variant="s1"
            color="text.secondary"
            sx={{ flex: 1, fontVariantNumeric: "tabular-nums" }}
          >
            {errorsLink ? (
              <Tooltip
                arrow
                describeChild
                title={`Open the ${formatCount(errors)} ${units.many} of this topic that logged an error in ${listName}`}
              >
                <Link
                  component="button"
                  type="button"
                  variant="s1"
                  color="text.primary"
                  underline="hover"
                  onClick={() => navigate(errorsLink)}
                  data-testid="close-loop-errors-link"
                  sx={{ verticalAlign: "baseline" }}
                >
                  {formatCount(errors)} with errors
                </Link>
              </Tooltip>
            ) : (
              `${formatCount(errors)} with errors`
            )}
          </Typography>
          <Tooltip
            arrow
            describeChild
            title="Error Feed for the whole project, grouped by stack trace. It has no topic filter."
          >
            <Button
              size="small"
              color="inherit"
              endIcon={<Iconify icon="solar:arrow-right-linear" width={13} />}
              onClick={openErrorFeed}
            >
              Error Feed
            </Button>
          </Tooltip>
        </Stack>
      )}
      {showSilent && (
        <Stack
          direction="row"
          alignItems="flex-start"
          gap={1}
          data-testid="close-loop-silent"
        >
          <Iconify
            icon="solar:shield-warning-linear"
            width={13}
            sx={{ color: "text.secondary", mt: 0.25 }}
          />
          <Typography variant="s1" color="text.secondary">
            No errors: these {units.many} go wrong and no error is logged, so
            Error Feed shows nothing. Only behaviour shows the problem, and the
            eval is the way to catch it.
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}

LiveCloseLoop.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  unit: PropTypes.string,
  units: PropTypes.object,
  window: PropTypes.object.isRequired,
  goal: PropTypes.number,
  goalWhy: PropTypes.string,
  // Whether the topic is behind, as the server says; undefined when unknown.
  behind: PropTypes.bool,
  countGoal: PropTypes.object,
  route: PropTypes.object,
  errors: PropTypes.number,
  // The topic's sessions that logged an error, in Sessions (or Trace).
  errorsLink: PropTypes.string,
  silent: PropTypes.bool,
  alert: PropTypes.object,
  basic: PropTypes.bool,
  askDenied: PropTypes.bool,
  // Step 1 on a project that counts runs: the topic's question in Ask.
  onAsk: PropTypes.func,
};
