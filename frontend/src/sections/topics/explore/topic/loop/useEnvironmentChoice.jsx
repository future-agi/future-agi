import React, { lazy, Suspense, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Button, Link, MenuItem, TextField, Typography } from "@mui/material";
import { useConnectAvailability } from "src/api/agents/agentConnect";
import { useAgentDetail } from "src/api/agents/agentDetail";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { useGetProjectDetails } from "src/api/project/project-detail";
import { linkedEnvironmentsKey } from "src/api/simulate-environments/evidenceReview";
import { paths } from "src/routes/paths";
import { connectAgentFor } from "src/sections/agent-playground/agentsTabs";
import useConnectAgentPath from "src/sections/agent-playground/useConnectAgentPath";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { IMPORT_PARAM } from "src/sections/simulate/environments/evidence/evidence.constants";
import { handoffTarget } from "src/sections/simulate/environments/evidence/sourcePanel";
import {
  CONNECTING_AGENT,
  saveReturnToTopic,
} from "src/sections/simulate/environments/workspace/returnToTopic";
import { metric } from "../../exploreModel";
import { withoutCohort } from "../../live/liveCohort";
import {
  SHORT,
  caseCounts,
  counted,
  defaultTestFocus,
  environmentSituation,
  takesCases,
  testIds,
  testTotals,
  testsLine,
} from "./loopModel";

// Build tests, as an environment: the topic's sessions that went wrong become
// tests an agent is run against. They go to an environment of the project's
// own agent, through Simulate's Add scenarios, where drafts are reviewed. With
// none yet the same place builds one for that agent, or first asks which agent
// has these sessions; the topic's page finds all of it again by itself.

const BuildEnvironmentDialog = lazy(
  () =>
    import(
      "src/sections/agent-playground/connected/detail/BuildEnvironmentDialog"
    ),
);
const LinkAgentPickerDialog = lazy(() =>
  import("src/sections/projects/ProjectAgentLink").then((module) => ({
    default: module.LinkAgentPickerDialog,
  })),
);

const environmentPath = (id) =>
  paths.dashboard.simulate.environments.detail(id);
const scenariosPath = (id) =>
  paths.dashboard.simulate.environments.workspaceTab(id, "scenarios");
const reviewPath = (one) =>
  `${scenariosPath(one.environment_id)}&${IMPORT_PARAM}=${one.import_id}`;

const nameOf = (environment) => environment?.name || environment?.id;
// The agent picker's own first page, so choosing one reads nothing again.
const AGENTS_READ = { page: 0, pageSize: 100, search: "", filters: null };

/**
 * Where the project stands with environments (`environmentSituation`), read
 * while Build tests is open: its environments, whether this installation runs
 * any, and the agent it is linked to.
 */
export function useEnvironmentSituation({ projectId, environments, enabled }) {
  const runner = useConnectAvailability({ enabled });
  const ready = (environments.data ?? []).some(takesCases);
  // The project's agent, for one with no environment that takes sessions.
  const asks = enabled && environments.isSuccess && !ready;
  const project = useGetProjectDetails(projectId, asks, false, {
    errorHandled: true,
  });
  const isError = environments.isError || (asks && project.isError);
  const isLoading =
    !isError &&
    (environments.isLoading ||
      (enabled && runner.isLoading) ||
      (asks && project.isLoading));
  return {
    isError,
    isLoading,
    projectName: project.data?.name,
    refetch: () => {
      if (environments.isError) environments.refetch();
      if (project.isError) project.refetch();
    },
    situation:
      isError || isLoading
        ? null
        : environmentSituation({
            environments: environments.data ?? [],
            linkedAgent: project.data?.linked_agent ?? null,
            runner: runner.data,
          }),
  };
}

/** "32 that went wrong", "the newest 50 of 120 that went wrong". */
function sentWords(ids, topic, lens) {
  const { wrong } = caseCounts(topic, lens);
  const words = lens === SHORT ? "that show it" : "that went wrong";
  return wrong > ids.length
    ? `${formatCount(ids.length)} of ${formatCount(wrong)} ${words}`
    : `${formatCount(ids.length)} ${words}`;
}

/**
 * What the drawer shows for the environment choice: ConfirmStepDrawer's
 * props, and `dialogs`, which open over it. `tests` is what the topic's
 * sessions became already (useTopicLoop), `state` the project's situation
 * (useEnvironmentSituation) and `simulation` what a finished run found.
 */
export function useEnvironmentChoice({
  projectId,
  topic,
  lens,
  window,
  unit,
  units,
  filterText,
  cases,
  tests,
  state,
  simulation,
  onClose,
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const queryClient = useQueryClient();
  const { situation } = state;
  const [picked, setPicked] = useState(null);
  // More sessions for an environment that has some of the topic's.
  const [adding, setAdding] = useState(false);
  const [dialog, setDialog] = useState(null);
  const made = (tests ?? []).filter((one) => testTotals([one]).inside > 0);
  const agent = situation?.agent ?? null;
  // The dialog builds from the agent's own page's read of it.
  const detail = useAgentDetail(agent?.id, { enabled: dialog === "build" });
  // With no agent to choose from, the person is sent to connect one at once.
  const agents = useConnectedAgents(AGENTS_READ, {
    enabled: situation?.kind === "link",
  });
  const connectPath = useConnectAgentPath();

  const ids = testIds(cases.data?.wrong);
  const kind = unit === "sessions" ? "session" : "trace";
  // The way back opens the whole topic: a filter that is on lives in this
  // page alone and is gone once it is left (liveCohort.js).
  const here = () => {
    const params = new URLSearchParams(location.search);
    params.delete("action");
    params.delete("passes");
    return `${location.pathname}${withoutCohort(params)}`;
  };
  const leadBack = (environmentId, waits) =>
    saveReturnToTopic({
      href: here(),
      name: topic.name,
      environmentId,
      waits,
      filtered: Boolean(filterText),
      units: units.many,
    });
  const openIn = (path, environmentId, waits = false) => {
    leadBack(environmentId, waits);
    onClose();
    navigate(path);
  };

  const ready = situation?.kind === "ready" ? situation.environments : [];
  const sentTo = made.find((one) =>
    ready.some((env) => env.id === one.environment_id),
  )?.environment_id;
  const target =
    ready.find((env) => env.id === (picked ?? sentTo)) ?? ready[0] ?? null;
  const send = () => {
    leadBack(target.id, false);
    onClose();
    navigate(handoffTarget(target.id, kind), {
      state: {
        source: "observe",
        projectId,
        kind,
        ids,
        topic: { topic_id: topic.id, name: topic.name, filters: filterText },
        window: { start: window.start, end: window.end },
      },
    });
  };

  const dialogs = (
    <Suspense fallback={null}>
      {dialog === "link" && (
        <LinkAgentPickerDialog
          projectId={projectId}
          projectName={state.projectName}
          onClose={() => setDialog(null)}
          onConnect={() => leadBack(CONNECTING_AGENT, true)}
        />
      )}
      {dialog === "build" && detail.data && !detail.data.initialCheckStep && (
        <BuildEnvironmentDialog
          agent={detail.data}
          open
          initialTestFocus={defaultTestFocus(topic, lens)}
          onBuilding={(environmentId) => {
            leadBack(environmentId, true);
            queryClient.invalidateQueries({
              queryKey: linkedEnvironmentsKey(projectId),
            });
            onClose();
          }}
          onClose={() => setDialog(null)}
        />
      )}
    </Suspense>
  );

  const result = simulation
    ? [
        {
          label: "Last fix tried",
          value: `${metric(simulation.with_fix, "pct")} pass with it · ${metric(simulation.was, "pct")} before`,
        },
      ]
    : [];

  // What is there already, each environment with what became of the sessions.
  if (made.length && !adding) {
    const review = made.find((one) => one.to_review > 0);
    const first = review ?? made[0];
    const drafting = made.some((one) => one.drafting > 0);
    return {
      dialogs,
      rows: [
        ...made.map((one) => ({
          label: "In",
          key: one.environment_id,
          value: (
            <>
              <Link
                component="button"
                type="button"
                variant="s1"
                color="text.primary"
                underline="always"
                onClick={() =>
                  openIn(scenariosPath(one.environment_id), one.environment_id)
                }
                sx={{ textAlign: "left", verticalAlign: "baseline" }}
              >
                {one.environment_name}
              </Link>
              {` · ${testsLine(one)}`}
            </>
          ),
        })),
        ...result,
      ],
      children: (
        <Typography variant="s1" color="text.secondary">
          {review
            ? "A draft becomes a test once you add it. Nothing is run before that."
            : drafting
              ? "Drafts are being written; you can leave. They wait here for your review."
              : "They run against your agent there, so a change can be tried before it is released."}
        </Typography>
      ),
      extraAction: target ? (
        <Button
          size="small"
          color="inherit"
          onClick={() => setAdding(true)}
          sx={{ mr: "auto" }}
        >
          Add more
        </Button>
      ) : null,
      cancelLabel: "Close",
      confirmLabel: review ? "Review drafts" : "Open environment",
      onConfirm: () =>
        openIn(
          review ? reviewPath(first) : scenariosPath(first.environment_id),
          first.environment_id,
        ),
    };
  }

  if (state.isError)
    return {
      dialogs,
      loadError: "This project's environments couldn't be read.",
      onRetry: state.refetch,
    };
  if (!situation) return { dialogs, loading: true };

  const environment = situation.environment ?? null;
  const open = environment && {
    confirmLabel: "Open environment",
    onConfirm: () =>
      openIn(
        environmentPath(environment.id),
        environment.id,
        situation.kind !== "closed",
      ),
  };
  const buildLabel =
    dialog === "build" && detail.isLoading ? "Opening…" : "Build environment";
  const checking =
    dialog === "build" && Boolean(detail.data?.initialCheckStep)
      ? `${agent.name} is still being read. Build its environment when that is done.`
      : null;
  const buildError =
    dialog === "build" && detail.isError
      ? "The agent couldn't be read. Try again."
      : null;
  const build = () => {
    if (detail.isError) detail.refetch();
    setDialog("build");
  };

  switch (situation.kind) {
    case "unavailable":
      return {
        dialogs,
        notice: situation.reason,
        noticeSeverity: "info",
        cancelLabel: "Close",
      };
    case "building":
      return {
        dialogs,
        notice: `“${nameOf(environment)}” is being built. You can leave: when it is ready, this step adds the ${units.many} to it.`,
        noticeSeverity: "info",
        cancelLabel: "Close",
        ...open,
      };
    case "waiting":
      return {
        dialogs,
        notice: `“${nameOf(environment)}” waits for an answer from you before it can be built.`,
        cancelLabel: "Close",
        ...open,
      };
    case "stopped":
      return {
        dialogs,
        notice:
          checking ??
          `The build of “${nameOf(environment)}” stopped, so it takes no ${units.many} yet.`,
        error: buildError,
        cancelLabel: "Close",
        ...open,
        extraAction: agent ? (
          <Button
            size="small"
            color="inherit"
            disabled={dialog === "build" && detail.isLoading}
            onClick={build}
            sx={{ mr: "auto" }}
          >
            Build a new one
          </Button>
        ) : null,
      };
    case "closed":
      return {
        dialogs,
        notice: `“${nameOf(environment)}” keeps no versions on this installation, so ${units.many} can't be drafted into tests there. A dataset works without one.`,
        noticeSeverity: "info",
        cancelLabel: "Close",
        ...open,
      };
    case "link":
      if (agents.data?.total === 0)
        return {
          dialogs,
          children: (
            <Typography variant="s1" color="text.secondary">
              {`An environment runs your agent, and no agent is connected here yet. Connect the one that has these ${units.many}, then come back to build its environment. You do this once for the project.`}
            </Typography>
          ),
          confirmLabel: "Connect the agent",
          onConfirm: () =>
            openIn(
              connectAgentFor(connectPath, {
                projectId,
                projectName: state.projectName,
              }),
              CONNECTING_AGENT,
              true,
            ),
        };
      return {
        dialogs,
        children: (
          <Typography variant="s1" color="text.secondary">
            {`An environment runs your agent, and no agent here is linked to these ${units.many} yet. Say which one has them, or connect it. You do this once for the project.`}
          </Typography>
        ),
        busy: agents.isLoading,
        confirmLabel: "Choose the agent",
        onConfirm: () => setDialog("link"),
      };
    case "build":
      return {
        dialogs,
        rows: [
          { label: "Agent", value: agent.name || "–" },
          { label: "Tests", value: defaultTestFocus(topic, lens) },
          { label: "Credits", value: "Used by the build" },
        ],
        children: (
          <Typography variant="s1" color="text.secondary">
            {`It is built first, which takes a while; you can leave. When it is ready, this step adds the ${units.many} to it.`}
          </Typography>
        ),
        notice: checking,
        noticeSeverity: "info",
        error: buildError,
        busy: dialog === "build" && detail.isLoading,
        confirmLabel: buildLabel,
        confirmTip: "Opens the build with this filled in. Nothing starts yet.",
        onConfirm: build,
      };
    default:
      break;
  }

  // Ready: the sessions go in.
  const { unclear } = caseCounts(topic, lens);
  // Sent before, and nothing is left of it there: the review says why.
  const lost = (tests ?? []).filter(
    (one) => one.sent > 0 && testTotals([one]).inside === 0,
  );
  return {
    dialogs,
    loading: cases.isLoading,
    loadError: cases.isError ? "The cases couldn't be read." : null,
    onRetry: () => cases.refetch(),
    rows: [
      {
        label: "Cases",
        value: ids.length ? sentWords(ids, topic, lens) : "None",
      },
      ...(filterText ? [{ label: "Only where", value: filterText }] : []),
      ...(ready.length === 1
        ? [{ label: "Goes to", value: nameOf(target) }]
        : []),
      ...(target.agent?.name && ready.length === 1
        ? [{ label: "Runs", value: target.agent.name }]
        : []),
      ...lost.map((one) => ({
        label: "Sent before",
        key: `lost-${one.environment_id}`,
        value: (
          <>
            {`${counted(one.sent, units)} to ${one.environment_name}, none a test now. `}
            <Link
              component="button"
              type="button"
              variant="s1"
              color="text.primary"
              underline="always"
              onClick={() => openIn(reviewPath(one), one.environment_id)}
              sx={{ verticalAlign: "baseline" }}
            >
              See why
            </Link>
          </>
        ),
      })),
      ...result,
      { label: "Credits", value: "None now; used when the tests are drafted" },
    ],
    children: (
      <>
        {ready.length > 1 && (
          <TextField
            select
            size="small"
            label="Goes to"
            value={target.id}
            onChange={(event) => setPicked(event.target.value)}
            helperText={
              target.agent?.name ? `Runs ${target.agent.name}` : undefined
            }
          >
            {ready.map((env) => (
              <MenuItem key={env.id} value={env.id}>
                {nameOf(env)}
              </MenuItem>
            ))}
          </TextField>
        )}
        <Typography variant="s1" color="text.secondary">
          {`Next you see them in Simulate, where a test is drafted for each. You review the drafts before they join. A ${units.one} already there is not added twice.`}
        </Typography>
      </>
    ),
    notice:
      cases.data && !ids.length
        ? unclear
          ? `Nobody can tell how these ${units.many} ended, so there is no case to test.`
          : `No ${units.many} of this topic went wrong in this window.`
        : null,
    cancelLabel: made.length ? "Back" : "Cancel",
    onCancel: made.length ? () => setAdding(false) : undefined,
    confirmLabel: "Add to environment",
    confirmTip: `Hands ${counted(ids.length, units)} to ${nameOf(target)}.`,
    confirmDisabled: !ids.length,
    onConfirm: send,
  };
}
