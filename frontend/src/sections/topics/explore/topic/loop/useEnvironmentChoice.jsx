import React, { lazy, Suspense, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Button,
  Link,
  MenuItem,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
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
import { CONNECTING_AGENT } from "src/sections/simulate/environments/workspace/returnToTopic";
import { metric } from "../../exploreModel";
import {
  EPOCH_WORDS,
  SHORT,
  byHandWords,
  caseCounts,
  counted,
  defaultTestFocus,
  environmentSituation,
  fixThrough,
  nextTests,
  takesCases,
  testTotals,
  testsLine,
  testsTodo,
} from "./loopModel";
import { useLeadBack } from "./useLeadBack";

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
// The environment's own review of what is not saved, with Validate and Save
// (WorkspaceDraftBar).
const savePath = (one) =>
  `${scenariosPath(one.environment_id)}&reviewChanges=1`;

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

/**
 * "32 that went wrong", "50 of 120 that went wrong"; after those that are
 * there "50 more of 70 that went wrong", and at the end those left out there
 * before.
 */
function sentWords(next, topic, lens) {
  const words = lens === SHORT ? "that show it" : "that went wrong";
  const count = formatCount(next.ids.length);
  if (next.again) return `${count} left out there before. No other ${words}`;
  const before = next.sent + next.there + next.archived;
  const rest = caseCounts(topic, lens).wrong - before;
  return [
    count,
    before > 0 && "more",
    rest > next.ids.length && `of ${formatCount(rest)}`,
    words,
  ]
    .filter(Boolean)
    .join(" ");
}

/** A way inside the drawer to a page that says more. */
function InlineLink({ onClick, children }) {
  return (
    <Link
      component="button"
      type="button"
      variant="s1"
      color="text.primary"
      underline="always"
      onClick={onClick}
      sx={{
        fontFamily: "inherit",
        textAlign: "left",
        verticalAlign: "baseline",
      }}
    >
      {children}
    </Link>
  );
}
InlineLink.propTypes = {
  onClick: PropTypes.func.isRequired,
  children: PropTypes.node.isRequired,
};

// What the step's button does with the tests that are there, by what a
// person does next (`testsTodo`), the first of these that any of them asks.
const TODOS = ["review", "save", "draft", "wait", "run"];
const TODO_LABELS = {
  review: "Review drafts",
  save: "Save in environment",
  draft: "Draft them",
};

/**
 * What the drawer shows for the environment choice: ConfirmStepDrawer's
 * props, and `dialogs`, which open over it. `tests` is what the topic's
 * sessions became already, `shared` those that were sent there from elsewhere
 * (useTopicLoop), `state` the project's situation (useEnvironmentSituation)
 * and `simulation` what a finished run found.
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
  shared,
  state,
  simulation,
  onClose,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { situation } = state;
  const [picked, setPicked] = useState(null);
  // More sessions for an environment that has some of the topic's.
  const [adding, setAdding] = useState(false);
  const [dialog, setDialog] = useState(null);
  const made = (tests ?? []).filter((one) => testTotals([one]).inside > 0);
  const agent = situation?.agent ?? null;
  // The dialog builds from the agent's own page's read of it, and opens by
  // itself once an agent that was just connected has been read.
  const detail = useAgentDetail(agent?.id, {
    enabled: dialog === "build",
    pollCheck: true,
  });
  // With no agent to choose from, the person is sent to connect one at once.
  const agents = useConnectedAgents(AGENTS_READ, {
    enabled: situation?.kind === "link",
  });
  const connectPath = useConnectAgentPath();

  const kind = unit === "sessions" ? "session" : "trace";
  const leadBack = useLeadBack({ topic, units, filterText });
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
  // The next ones for it, after those that are there already.
  const entryOf = (list, id) =>
    (list ?? []).find((one) => one.environment_id === id);
  const sharedLine = (one) =>
    [
      one?.session_ids.length > 0 &&
        ` · ${counted(one.session_ids.length, units)} there already, not sent from here`,
      one?.archived_ids?.length > 0 &&
        ` · ${counted(one.archived_ids.length, units)} not sent from here, archived there`,
    ]
      .filter(Boolean)
      .join("");
  const next = nextTests(
    cases.data?.failing,
    entryOf(tests, target?.id),
    entryOf(shared, target?.id),
  );
  const { ids } = next;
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

  // Before it has a fix run, the review of its hand-over shows how it stands
  // and why it ended.
  const epochPath = (environmentId, { fix_run_id: fixRunId, import_id }) =>
    fixRunId
      ? paths.dashboard.simulate.environments.improvement(
          environmentId,
          fixRunId,
        )
      : reviewPath({ environment_id: environmentId, import_id });
  // What Simulate found, or how the Epoch that looks for it stands.
  const triedOn = fixThrough(simulation, units);
  const result = simulation
    ? [
        {
          label: "Last fix tried",
          value: (
            <>
              <InlineLink
                onClick={() =>
                  openIn(
                    epochPath(simulation.environment_id, simulation),
                    simulation.environment_id,
                  )
                }
              >
                {`${metric(simulation.with_fix, "pct")} pass with it · ${metric(simulation.was, "pct")} before`}
              </InlineLink>
              {triedOn && ` · tried on ${triedOn}`}
            </>
          ),
        },
      ]
    : [];
  const epochs = (tests ?? [])
    .filter((one) => EPOCH_WORDS[one.epoch?.state])
    .map((one) => ({
      label: "Epoch",
      key: `epoch-${one.environment_id}`,
      value: (
        <InlineLink
          onClick={() =>
            openIn(epochPath(one.environment_id, one.epoch), one.environment_id)
          }
        >
          {EPOCH_WORDS[one.epoch.state]}
        </InlineLink>
      ),
    }));

  // What is there already, each environment with what became of the sessions.
  if (made.length && !adding) {
    const todos = made.map((one) => ({ one, ...testsTodo(one) }));
    todos.sort((a, b) => TODOS.indexOf(a.todo) - TODOS.indexOf(b.todo));
    const [{ one: first, todo, says }] = todos;
    const goesOn =
      { review: reviewPath, draft: reviewPath, save: savePath }[todo] ??
      ((one) => scenariosPath(one.environment_id));
    const allThere = Boolean(cases.data?.failing.length) && !ids.length;
    return {
      dialogs,
      rows: [
        ...made.map((one) => ({
          label: "In",
          key: one.environment_id,
          value: (
            <>
              <InlineLink
                onClick={() =>
                  openIn(scenariosPath(one.environment_id), one.environment_id)
                }
              >
                {one.environment_name}
              </InlineLink>
              {` · ${testsLine(one, units)}${sharedLine(entryOf(shared, one.environment_id))}`}
            </>
          ),
        })),
        ...epochs,
        ...result,
      ],
      children: (
        <Typography variant="s1" color="text.secondary">
          {says}
          {todo === "run" &&
            byHandWords(ready.find((env) => env.id === first.environment_id))}
        </Typography>
      ),
      extraAction: target ? (
        <Tooltip
          arrow
          describeChild
          title={
            allThere
              ? `Every ${units.one} of this topic that went wrong in this window is there already.`
              : ids.length
                ? `The next ${counted(ids.length, units)}, after those that are there.`
                : cases.data
                  ? `No ${units.many} of this topic went wrong in this window.`
                  : ""
          }
        >
          <Box component="span" sx={{ mr: "auto" }}>
            <Button
              size="small"
              color="inherit"
              disabled={!ids.length}
              onClick={() => setAdding(true)}
            >
              Add more
            </Button>
          </Box>
        </Tooltip>
      ) : null,
      cancelLabel: "Close",
      confirmLabel: TODO_LABELS[todo] ?? "Open environment",
      confirmTip:
        todo === "draft"
          ? "Opens them in the environment and says what drafting costs. Nothing starts yet."
          : undefined,
      onConfirm: () => openIn(goesOn(first), first.environment_id),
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
  // Its first check: code is read, an address is called.
  const step = dialog === "build" ? detail.data?.initialCheckStep : null;
  const checking = step
    ? `${agent.name} is still being ${step === "reading" ? "read" : "checked"}. Build its environment when that is done.`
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
  const { unclear, total } = caseCounts(topic, lens);
  // Sent before, and nothing is left of it there: the review says why.
  const lost = (tests ?? []).filter(
    (one) => one.sent > 0 && testTotals([one]).inside === 0,
  );
  // None is left to send where they are all there, whoever sent them.
  const covered = !ids.length && next.sent + next.there + next.archived > 0;
  const elsewhere = next.there + next.archived > 0;
  // An archived test keeps its session, which is taken no second time.
  const shelved =
    testTotals([entryOf(tests, target.id)]).archived + next.archived > 0;
  let none = `No ${units.many} of this topic went wrong in this window.`;
  if (unclear > 0 && unclear === total)
    none = `Nobody can tell how these ${units.many} ended, so there is no case to test.`;
  else if (unclear > 0)
    none += ` ${formatCount(unclear)} ${unclear === 1 ? "has" : "have"} an unclear end.`;
  return {
    dialogs,
    loading: cases.isLoading,
    loadError: cases.isError ? "The cases couldn't be read." : null,
    onRetry: () => cases.refetch(),
    rows: [
      {
        label: "Cases",
        value: ids.length ? sentWords(next, topic, lens) : "None",
      },
      ...(filterText ? [{ label: "Only where", value: filterText }] : []),
      ...(next.there > 0
        ? [
            {
              label: "There already",
              value: `${counted(next.there, units)}, not sent from here`,
            },
          ]
        : []),
      ...(next.archived > 0
        ? [
            {
              label: "Archived there",
              value: `${counted(next.archived, units)}, not sent from here`,
            },
          ]
        : []),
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
            {`${counted(one.sent, units)} to ${one.environment_name}, ${one.archived > 0 ? `${formatCount(one.archived)} archived, none a test now` : "none a test now"}. `}
            <InlineLink
              onClick={() =>
                openIn(
                  one.archived > 0
                    ? scenariosPath(one.environment_id)
                    : reviewPath(one),
                  one.environment_id,
                )
              }
            >
              {one.archived > 0 ? "Open them" : "See why"}
            </InlineLink>
          </>
        ),
      })),
      ...epochs,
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
          {`Next you see them in Simulate, where a test is drafted for each. You review the drafts before they join. A ${units.one} already there is not added twice.${byHandWords(target)}`}
        </Typography>
      </>
    ),
    notice: covered
      ? `Every ${units.one} of this topic that went wrong in this window is in “${nameOf(target)}” already${elsewhere ? ", sent from another topic, a report or Observe" : ""}. It takes none of them twice.${shelved ? " Archived tests are not run: restore them there to have them back." : ""}${entryOf(shared, target.id)?.covers ? "" : " Choose more days to add others."}`
      : cases.data && !ids.length
        ? none
        : null,
    noticeSeverity: covered ? "info" : undefined,
    cancelLabel: made.length ? "Back" : "Cancel",
    onCancel: made.length ? () => setAdding(false) : undefined,
    ...(covered
      ? {
          confirmLabel: "Open environment",
          onConfirm: () => openIn(scenariosPath(target.id), target.id),
        }
      : {
          confirmLabel: "Add to environment",
          confirmTip: `Hands ${counted(ids.length, units)} to ${nameOf(target)}.`,
          confirmDisabled: !ids.length,
          onConfirm: send,
        }),
  };
}
