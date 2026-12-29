import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate, useSearchParams } from "react-router-dom";
import { Box, Button, Link, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { useErrorFeedStore } from "src/pages/dashboard/error-feed/store";
import { describeFilter } from "src/sections/projects/Insights/insightsScope";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useTopicAlerts } from "../../api/alertsApi";
import { CLOSE_LOOP_ID } from "../CloseLoop";
import EvalStep from "./EvalStep";
import RouteStep from "./RouteStep";
import TestsStep from "./TestsStep";
import WatchStep from "./WatchStep";
import { useLiveRead } from "../../live/liveApi";
import { topicListName } from "../../topicSessionsLink";
import { useTopicLoop } from "./loopApi";
import {
  SHORT,
  STEP_IDS,
  TRACKED_STEPS,
  askedStep,
  filterWords,
  fixLine,
  fixTip,
  goalLine,
  goalTip,
  mutedAlert,
  othersOn,
  ourAlert,
  planTip,
  reaches,
  shortCount,
  stepNumbers,
  testsState,
  watches,
} from "./loopModel";
import { useLeadBack } from "./useLeadBack";
import { useLoopSteps } from "./useLoopSteps";

// Close the loop on a live topic page (topic.js:1490-1525): "61% → goal
// 90% · fix 84%", "N/3 done" and three steps done in any order: Create eval
// (Cheaper model on a well-served, high-volume request) catches it from now
// on, Build tests turns its cases into a dataset or into tests in an
// environment, Track tells you after the release. Each step shows what it
// creates before it creates it, then a toast leads to what it made, with
// Undo. A step is done when what it made exists, which the server finds by
// the topic's id. On the falls-short lens a line says how many logged an
// error, with Error Feed, or why there is nothing there. Which steps show is
// `useLoopSteps`'s. The hints of its header open over the steps, so none of
// them takes the pointer.

const FLASH_MS = 1200;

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
}) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const card = useRef(null);
  const filtered = Boolean(window?.filters?.length);
  const filterText = filterWords(window?.filters, describeFilter);
  const leadBack = useLeadBack({ topic, units, filterText });
  // The open step, `{step, choice}`: the choice is the one an address asked
  // for in Build tests.
  const [active, setActive] = useState(null);
  const [flash, setFlash] = useState(null);
  const { steps, environments, runnerReady, canRun } = useLoopSteps({
    projectId,
    route,
    askDenied,
  });
  // Cheaper model hands off to Gateway: neither numbered nor counted.
  const tracked = steps.filter((id) => TRACKED_STEPS.has(id));
  const numbers = stepNumbers(tracked);
  const stepKey = steps.join(",");
  // What Simulate found when it tried this topic's fix: its newest run with
  // a winning change, "fix 84%" beside the goal.
  const simulations = useLiveRead(
    "simulations",
    { project_id: projectId, lens },
    canRun && !basic && (environments.data ?? []).length > 0,
  );
  const simulation =
    (simulations.data?.results ?? []).find(
      (result) => result?.topic_id === topic.id,
    ) ?? null;
  const fix = basic ? null : fixLine(simulation);
  const loop = useTopicLoop({
    projectId,
    topicId: topic.id,
    enabled: canRun,
  });
  const now = basic ? null : resolutionOf(topic);
  const line = basic
    ? null
    : goalLine({
        now,
        goal,
        goalWhy,
        countGoal: lens === SHORT ? countGoal : null,
        route,
      });
  // A topic of what goes wrong counts units a day, and so does its alert;
  // any other watches a rate. Another alert on the topic is not this one.
  const count =
    !basic && lens === SHORT ? shortCount(countGoal, topic, window) : null;
  const alerts = useTopicAlerts(projectId, topic.id, { enabled: canRun });
  const own = ourAlert(
    alerts.data?.alerts ?? [alert],
    count ? "count" : basic ? "errors" : "resolution",
  );
  // An address names the alert somebody came to change (`?alert=`): Track
  // opens on that one, never on another of the topic's in its place, and goes
  // on showing it while it is on.
  const [named, setNamed] = useState(null);
  const tracking = active?.step === STEP_IDS.watch;
  const namedAlert =
    alerts.data?.alerts?.find((one) => one.id === named && watches(one)) ??
    null;
  const watched =
    namedAlert && (tracking || namedAlert.status === "on") ? namedAlert : own;
  const awaited = tracking && Boolean(named) && !namedAlert;
  const missing =
    awaited && !alerts.isFetching && Boolean(alerts.isError || alerts.data);
  const made = loop.data;
  const done = {
    [STEP_IDS.eval]: Boolean(made?.eval) && made.eval.status !== "paused",
    [STEP_IDS.tests]: testsState({
      dataset: made?.dataset,
      tests: made?.tests,
      shared: made?.shared,
    }).done,
    [STEP_IDS.watch]: watched?.status === "on" && reaches(watched),
  };
  const nDone = tracked.filter((id) => done[id]).length;
  // Days that hold none of the topic's sessions show the card for what was
  // made of it, wherever that was, or for the step somebody was sent here for.
  const [called, setCalled] = useState(false);
  const idle =
    !topic.sessions &&
    !watched &&
    !made?.eval &&
    !made?.dataset &&
    !made?.tests?.length &&
    !made?.shared?.length &&
    !loop.isError &&
    !called &&
    !askedStep(params.get("action"));

  useEffect(() => {
    const action = params.get("action");
    const asked = askedStep(action);
    if (!asked && action !== "fix") return undefined;
    if (asked) setCalled(true);
    card.current?.scrollIntoView?.({ block: "center" });
    card.current?.focus?.({ preventScroll: true });
    if (!asked || !stepKey.split(",").includes(asked.step)) return undefined;
    if (asked.step === STEP_IDS.watch) setNamed(params.get("alert"));
    // An alert watches the whole topic, so not with filters on.
    if (canRun && !(filtered && asked.step === STEP_IDS.watch))
      setActive(asked);
    // The step another page sent the person here for is outlined.
    setFlash(asked.step);
    const timer = setTimeout(() => setFlash(null), FLASH_MS);
    return () => clearTimeout(timer);
  }, [params, filtered, canRun, stepKey]);

  if (!canRun || idle) return null;

  // A drawer leaves the address it was opened by, so moving on (opening a
  // conversation, a new time range) never opens it again.
  const leaveAction = () => {
    if (!askedStep(params.get("action"))) return;
    setParams(
      (current) => {
        const next = new URLSearchParams(current);
        next.delete("action");
        // The eval's seeded "Passes when" goes with the step that read it, and
        // so does the alert Track was opened on.
        next.delete("passes");
        next.delete("alert");
        return next;
      },
      { replace: true },
    );
  };
  const open = (step) => () => {
    if (!namedAlert) setNamed(null);
    setActive({ step });
  };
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
  const showErrors = lens === SHORT && errors > 0 && !silent;
  const listName = topicListName(unit);
  const showSilent =
    !showErrors && (silent || (lens === SHORT && errors === 0));

  const stepOf = (id) => {
    const n = numbers[id] ?? null;
    const props = {
      projectId,
      topic,
      units,
      n,
      open: active?.step === id,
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
    if (id === STEP_IDS.eval)
      return (
        <EvalStep
          {...props}
          lens={lens}
          window={window}
          unit={unit}
          loop={loop}
          filtered={filtered}
        />
      );
    if (id === STEP_IDS.tests)
      return (
        <TestsStep
          {...props}
          asked={active?.step === id ? active.choice ?? null : null}
          lens={lens}
          window={window}
          unit={unit}
          loop={loop}
          environments={environments}
          runnerReady={runnerReady}
          simulation={simulation}
          filterText={filterText}
        />
      );
    return (
      <WatchStep
        {...props}
        open={tracking && !awaited}
        lens={lens}
        basic={basic}
        now={now ?? undefined}
        // On a route the plan's guard is what Track keeps.
        goal={(route ? route.guard : goal) ?? undefined}
        behind={route ? undefined : behind}
        count={count}
        alert={watched}
        muted={mutedAlert(alerts.data?.alerts, watched)}
        others={alerts.data ? othersOn(alerts.data.alerts, watched) : null}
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
      // A message of a step goes above the card, not over its tiles.
      data-toast-clear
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
          disableInteractive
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
            <Tooltip
              arrow
              describeChild
              disableInteractive
              title={goalTip(line)}
            >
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
                disableInteractive
                title={fixTip(simulation, units.many)}
              >
                <Link
                  component="button"
                  type="button"
                  variant="s1"
                  fontWeight={600}
                  underline="hover"
                  data-testid="close-loop-fix"
                  onClick={() => {
                    leadBack(simulation.environment_id);
                    navigate(
                      paths.dashboard.simulate.environments.improvement(
                        simulation.environment_id,
                        simulation.fix_run_id,
                      ),
                    );
                  }}
                  sx={{
                    color: "status.success.fg",
                    verticalAlign: "baseline",
                    whiteSpace: "pre",
                  }}
                >
                  {` · ${fix}`}
                </Link>
              </Tooltip>
            )}
          </Typography>
        )}
        <Box sx={{ flex: 1 }} />
        <Tooltip
          arrow
          describeChild
          disableInteractive
          title={
            tracked.length < steps.length
              ? "Done when what a step made exists: the dataset or the tests, the alert. Routing rules live in Gateway, so Cheaper model carries no number and is not counted."
              : "Done when what a step made exists: the eval, the dataset or the tests, the alert."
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
            sm: `repeat(${steps.length},minmax(0,1fr))`,
          },
          gap: 1,
          mx: -1.25,
        }}
      >
        {steps.map((id) => (
          <React.Fragment key={id}>{stepOf(id)}</React.Fragment>
        ))}
      </Box>
      {missing && (
        <Typography variant="s1" color="text.secondary" role="status">
          {alerts.isError
            ? "The alert to change couldn't be read. Reload the page to try again."
            : "The alert you came to change is no longer on this topic."}
        </Typography>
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
            Few errors: these {units.many} go wrong with few or no errors
            logged, so Error Feed shows little. Mostly behaviour shows the
            problem, and the eval is the way to catch it.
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
  // The page's own alert, until every alert on the topic is read.
  alert: PropTypes.object,
  basic: PropTypes.bool,
  askDenied: PropTypes.bool,
};
