import PropTypes from "prop-types";
import React, { useEffect, useState } from "react";
import { useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Drawer,
  IconButton,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import {
  useAgentEnvironments,
  useLinkObserveProject,
  useSetObservability,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { ENV_STATUS } from "src/sections/simulate/environments/myEnvironments.constants";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { sourceLabel } from "src/sections/common/agents/connectedAgentLabels";
import { agentDetailPath } from "./agentDetailTabs";
import {
  MOVE_PROJECT_WARNING,
  isCodeAgentKind,
  isHostedPollingSource,
  observeSlugOf,
  parseProjectLinkConflict,
} from "./autoTracerCatalog";
import { observeProjectPath } from "./observeProject";
import BuildEnvironmentButton from "./BuildEnvironmentButton";
import { LineSkeleton } from "./bits";
import LinkTracingProjectPanel from "./LinkTracingProjectPanel";
import ObserveProjectPicker from "src/sections/common/agents/ObserveProjectPicker";
import SendTracesSetup from "./SendTracesSetup";

const NEXT_STEPS_HIDDEN_PREFIX = "agent.nextSteps.hidden.";

const ENDED_UNBUILT = new Set([
  ENV_STATUS.FAILED,
  ENV_STATUS.CANCELLED,
  ENV_STATUS.EXPIRED,
  ENV_STATUS.SOURCE_FAILED,
]);

const readHidden = (agentId) => {
  if (!agentId) return false;
  try {
    return (
      localStorage.getItem(`${NEXT_STEPS_HIDDEN_PREFIX}${agentId}`) === "1"
    );
  } catch {
    return false;
  }
};

const writeHidden = (agentId, hidden) => {
  if (!agentId) return;
  try {
    const key = `${NEXT_STEPS_HIDDEN_PREFIX}${agentId}`;
    if (hidden) localStorage.setItem(key, "1");
    else localStorage.removeItem(key);
  } catch {
    // Ignore storage quota or private-mode failures.
  }
};

const DRAWER_TITLE = {
  both: "Set up tracing",
  link: "Link a tracing project",
  setup: "Set up tracing",
};

/**
 * Right-hand tracing drawer kept exported for AgentDefinitionTab.
 * Uses the real 6-language traceAI auto-tracer and grouped Tracing project picker.
 */
export function ConnectTracesDrawer({
  agent,
  open,
  onClose,
  canEdit,
  mode = "both",
}) {
  const showSetup = mode !== "link";
  const showLink = mode !== "setup";
  const { enqueueSnackbar } = useSnackbar();
  const linked = agent.observeProject;
  const [picked, setPicked] = useState(linked);
  const [conflict, setConflict] = useState(null);
  const link = useLinkObserveProject(agent.id, { errorHandled: true });

  const close = () => {
    setPicked(linked);
    setConflict(null);
    onClose();
  };

  const submitLink = (confirmMove = false) => {
    if (!picked) return;
    setConflict(null);
    link.mutate(
      { projectId: picked.id, confirmMove },
      {
        onSuccess: () => {
          enqueueSnackbar(`Linked to ${picked.name}`, { variant: "success" });
          onClose();
        },
        onError: (e) => {
          const parsed = parseProjectLinkConflict(e);
          if (parsed) {
            setConflict(parsed);
            return;
          }
          enqueueSnackbar(errorMessage(e, "Couldn't link that project"), {
            variant: "error",
          });
        },
      },
    );
  };

  const projectName = linked?.name || picked?.name || observeSlugOf(agent.name);

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={close}
      PaperProps={{
        role: "dialog",
        "aria-labelledby": "connect-traces-title",
        sx: { width: { xs: "100%", md: 640 } },
      }}
      TransitionProps={{
        onEnter: () => {
          setPicked(linked);
          setConflict(null);
        },
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 3,
          py: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography
          id="connect-traces-title"
          sx={{ typography: "s1_2", fontWeight: 600, flex: 1 }}
        >
          {DRAWER_TITLE[mode]}
        </Typography>
        <IconButton size="small" onClick={close} aria-label="Close">
          <Iconify icon="solar:close-circle-linear" width={18} />
        </IconButton>
      </Stack>
      <Box sx={{ px: 3, py: 3, flex: 1, overflowY: "auto" }}>
        {open && showSetup && (
          <SendTracesSetup
            projectName={projectName}
            agentId={agent.id}
            agentKind={agent.agentKind}
            source={agent.source}
            provider={agent.provider}
            entry={agent.tracingSetup?.entry}
            instrumentorPackages={agent.tracingSetup?.instrumentorPackages}
            githubWriteAccess={agent.tracingSetup?.githubWriteAccess}
            githubAppConfigured={agent.tracingSetup?.githubAppConfigured}
            canEdit={canEdit}
            hasLinkedProject={Boolean(linked)}
          />
        )}
        {open && !showSetup && (
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            This agent already sends traces. Pick the tracing project its app
            registers them with.
          </Typography>
        )}
      </Box>
      {showLink && (
        <Stack
          spacing={1}
          sx={{
            px: 3,
            py: 2,
            borderTop: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          <Typography
            component="label"
            htmlFor="production-project"
            sx={{ typography: "s2_1", fontWeight: 500 }}
          >
            Tracing project
          </Typography>
          <Stack direction="row" alignItems="flex-start" spacing={1}>
            <ObserveProjectPicker
              id="production-project"
              value={picked}
              enabled={open}
              disabled={!canEdit}
              currentAgentId={agent.id}
              placeholder="Choose a tracing project"
              showMoveWarning
              onChange={(next) => {
                setPicked(next);
                setConflict(null);
              }}
            />
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={
                !picked ||
                picked.id === linked?.id ||
                !canEdit ||
                link.isPending ||
                Boolean(conflict?.activePoller)
              }
              onClick={() => submitLink(false)}
              sx={{ flexShrink: 0 }}
            >
              Link project
            </Button>
          </Stack>
          {conflict && (
            <Alert
              severity={conflict.activePoller ? "error" : "warning"}
              action={
                !conflict.activePoller ? (
                  <Button
                    size="small"
                    color="inherit"
                    disabled={link.isPending}
                    onClick={() => submitLink(true)}
                  >
                    Move project here
                  </Button>
                ) : undefined
              }
            >
              {conflict.activePoller
                ? conflict.message
                : `${conflict.linkedAgent?.name || "Another agent"} uses ${picked?.name || "this project"}. ${MOVE_PROJECT_WARNING}`}
            </Alert>
          )}
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Once your app sends traces, pick the tracing project you registered
            it with.
          </Typography>
        </Stack>
      )}
    </Drawer>
  );
}

ConnectTracesDrawer.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  canEdit: PropTypes.bool.isRequired,
  mode: PropTypes.oneOf(["both", "link", "setup"]),
};

function PathCell({
  eyebrow,
  title,
  body,
  unlocks,
  done,
  action,
  secondary,
  tertiary,
  actionNode,
  primary,
  testId,
}) {
  const buttons = [action, secondary, tertiary].filter(Boolean);
  return (
    <Stack
      spacing={0.5}
      sx={{ px: 2, py: 1.5, minWidth: 0 }}
      data-testid={testId}
    >
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography
          sx={{ typography: "s2", fontWeight: 500, color: "text.secondary" }}
        >
          {eyebrow}
        </Typography>
        {done && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.25}
            sx={{ color: "text.secondary" }}
          >
            <Iconify icon="solar:check-circle-linear" width={13} />
            <Typography sx={{ typography: "s2", color: "inherit" }}>
              Done
            </Typography>
          </Stack>
        )}
      </Stack>
      <Typography sx={{ typography: "s2_1", fontWeight: 500 }}>
        {title}
      </Typography>
      <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
        {body}
      </Typography>
      {unlocks && (
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {unlocks}
        </Typography>
      )}
      {(actionNode || buttons.length > 0) && <Box sx={{ flexGrow: 1 }} />}
      {actionNode && (
        <Stack direction="row" spacing={1} sx={{ pt: 1 }}>
          {actionNode}
        </Stack>
      )}
      {!actionNode && buttons.length > 0 && (
        <Stack
          direction="row"
          spacing={1}
          flexWrap="wrap"
          useFlexGap
          sx={{ pt: 1 }}
        >
          {buttons.map((one, i) => (
            <CustomTooltip
              key={one.label}
              show={!!one.tooltip}
              title={one.tooltip || ""}
              size="small"
              arrow
            >
              <span>
                <Button
                  size="small"
                  variant={primary && i === 0 ? "contained" : "outlined"}
                  color={primary && i === 0 ? "primary" : "inherit"}
                  disabled={!!one.disabled}
                  onClick={one.onClick}
                >
                  {one.label}
                </Button>
              </span>
            </CustomTooltip>
          ))}
        </Stack>
      )}
    </Stack>
  );
}

PathCell.propTypes = {
  eyebrow: PropTypes.string,
  title: PropTypes.node,
  body: PropTypes.node,
  unlocks: PropTypes.string,
  done: PropTypes.bool,
  action: PropTypes.object,
  secondary: PropTypes.object,
  tertiary: PropTypes.object,
  actionNode: PropTypes.node,
  primary: PropTypes.bool,
  testId: PropTypes.string,
};

const CONFIRM = {
  unlink: {
    title: (name) => `Unlink ${name}?`,
    body: "Next steps stops showing where this agent's production traces land. The tracing project and its traces stay in Observe, and simulation traces are not affected.",
    action: "Unlink",
  },
  turnOff: {
    title: () => "Turn off observability?",
    body: "We stop pulling this agent's calls into its tracing project. Calls already pulled stay there.",
    action: "Turn off",
  },
};

/**
 * Next steps on the Agent Detail Overview tab:
 * - Legacy unlinked agents show "Link a tracing project" and cannot hide Next
 *   steps, while Build environment is enabled right away.
 * - Linked agents can hide Next steps (stored in localStorage) and can build
 *   an environment immediately, even while waiting for the first trace.
 * - Supports `?setup=tracing` to auto-open inline Set up tracing, and
 *   `?setup=project` the choice of its project, also where it has one, on the
 *   one `projectId` and `projectName` say.
 */
export default function AgentNextSteps({ agent }) {
  const navigate = useNavigate();
  const { search } = useLocation();
  const [searchParams, setSearchParams] = useSearchParams();
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();
  const managed = Boolean(agent?.managedByEnvironment);
  const canEditRole =
    !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const canEdit = canEditRole && !managed;
  const denied = (action) =>
    managed
      ? "An environment manages this agent; change it from there."
      : canEditRole
        ? ""
        : `You don't have permission to ${action}.`;

  const setup = searchParams.get("setup");
  const setupRequested = setup === "tracing" || setup === "project";
  const [panelMode, setPanelMode] = useState(null);
  const [askedProject, setAskedProject] = useState(null);
  const [confirming, setConfirming] = useState(null);
  const [hidden, setHidden] = useState(() => readHidden(agent.id));

  const link = useLinkObserveProject(agent.id, { errorHandled: true });
  const observability = useSetObservability(agent.id, { errorHandled: true });
  const environments = useAgentEnvironments(agent.id);

  const isCode = isCodeAgentKind(agent.agentKind, agent.source);
  const isHosted = isHostedPollingSource(agent.source, agent.provider);
  const isPhone = agent.source === "phone";
  const project = agent.observeProject ?? null;
  const noProject = !project && !isPhone;
  const waitingForFirstTrace =
    Boolean(project) && !isHosted && project.hasTraces === false;
  const hostedObsOff =
    Boolean(project) && isHosted && !agent.observabilityEnabled;
  const tracesDone =
    isPhone ||
    (Boolean(project) &&
      (isHosted
        ? Boolean(agent.observabilityEnabled)
        : project.hasTraces !== false));
  const provider = agent.source ?? agent.provider;
  const envLoading = environments.isLoading;
  const envs = environments.data ?? [];
  // A list that could not be read: go by the agent's own count.
  const envDone = environments.data
    ? envs.some((e) => e.status === ENV_STATUS.READY || e.lastRun)
    : !envLoading && agent.environmentCount > 0;
  const envCount = envDone
    ? 0
    : envs.filter((e) => !ENDED_UNBUILT.has(e.status)).length;
  const envPending = envCount > 0;
  const busy = link.isPending || observability.isPending;

  useEffect(() => {
    setHidden(readHidden(agent.id));
  }, [agent.id]);

  useEffect(() => {
    if (!setupRequested) return;
    setHidden(false);
    if (isPhone) {
      setPanelMode(null);
    } else if (!project || setup === "project") {
      setPanelMode("link");
    } else if (!isHosted) {
      setPanelMode("setup");
    }
    const id = searchParams.get("projectId");
    setAskedProject(
      id ? { id, name: searchParams.get("projectName") || id } : null,
    );
    const next = new URLSearchParams(searchParams);
    ["setup", "projectId", "projectName"].forEach((key) => next.delete(key));
    setSearchParams(next, { replace: true });
  }, [
    setup,
    setupRequested,
    project,
    isHosted,
    isPhone,
    searchParams,
    setSearchParams,
  ]);

  const hideCard = () => {
    setHidden(true);
    writeHidden(agent.id, true);
    enqueueSnackbar("Hidden — everything here is still on the agent's tabs.", {
      variant: "info",
    });
  };

  const showCard = () => {
    setHidden(false);
    writeHidden(agent.id, false);
  };

  // Can hide once linked.
  if (hidden && !noProject) {
    return (
      <Stack direction="row" justifyContent="flex-end">
        <Button
          size="small"
          variant="text"
          color="inherit"
          onClick={showCard}
          sx={{ color: "text.secondary" }}
        >
          Show next steps
        </Button>
      </Stack>
    );
  }

  const fail = (fallback) => (e) =>
    enqueueSnackbar(errorMessage(e, fallback), { variant: "error" });

  const confirm = () => {
    const done = () => setConfirming(null);
    if (confirming === "unlink") {
      link.mutate(
        { projectId: null },
        {
          onSuccess: () => {
            enqueueSnackbar(`Unlinked from ${project.name}`, {
              variant: "success",
            });
            done();
          },
          onError: fail("Couldn't unlink the tracing project"),
        },
      );
    } else {
      observability.mutate(
        { enabled: false },
        {
          onSuccess: () => {
            enqueueSnackbar("Observability is off", { variant: "success" });
            done();
          },
          onError: fail("Couldn't turn observability off"),
        },
      );
    }
  };

  const turnOn = () =>
    observability.mutate(
      { enabled: true },
      {
        onSuccess: () =>
          enqueueSnackbar("Observability is on", { variant: "success" }),
        onError: fail("Couldn't turn observability on"),
      },
    );

  const openInObserve = project && (
    <Link
      href={observeProjectPath(project.id)}
      target="_blank"
      rel="noopener"
      underline="hover"
      sx={{ fontWeight: 500 }}
    >
      Open in Observe
    </Link>
  );

  const panelOpen = panelMode !== null;

  let traces = null;
  if (isPhone) {
    traces = null;
  } else if (noProject) {
    traces = {
      title: "Get its traces",
      body: "No tracing project yet. Link the project its traces land in, or create one.",
      unlocks:
        "Error Feed finds issues in real calls, and Epoch can repair them.",
      action: panelOpen
        ? null
        : {
            label: "Link a tracing project",
            disabled: !canEdit || busy,
            tooltip: denied("link a tracing project"),
            onClick: () => setPanelMode("link"),
          },
      secondary:
        !panelOpen && isHosted && provider
          ? {
              label: "Turn on observability",
              disabled: !canEdit || busy,
              tooltip: denied("turn on observability"),
              onClick: turnOn,
            }
          : null,
    };
  } else if (hostedObsOff) {
    traces = {
      title: project.name,
      body: `Linked to ${project.name} — its ${sourceLabel(provider)} calls come in once observability is on.`,
      unlocks: "Error Feed starts watching once observability is on.",
      action: panelOpen
        ? null
        : {
            label: "Turn on observability",
            disabled: !canEdit || busy,
            tooltip: denied("turn on observability"),
            onClick: turnOn,
          },
      secondary: panelOpen
        ? null
        : {
            label: "Change project",
            disabled: !canEdit || busy,
            tooltip: denied("change the tracing project"),
            onClick: () => setPanelMode("link"),
          },
    };
  } else if (waitingForFirstTrace) {
    const whereCopy = isCode
      ? "Add traceAI to its code."
      : "Add traceAI where it runs.";
    traces = {
      title: project.name,
      body: `Linked to ${project.name} — waiting for its first trace. ${whereCopy}`,
      unlocks: "Error Feed starts watching with the first trace.",
      action: panelOpen
        ? null
        : {
            label: "Set up tracing",
            disabled: false,
            onClick: () => setPanelMode("setup"),
          },
      secondary: panelOpen
        ? null
        : {
            label: "Change project",
            disabled: !canEdit || busy,
            tooltip: denied("change the tracing project"),
            onClick: () => setPanelMode("link"),
          },
    };
  } else if (isHosted) {
    traces = {
      title: project.name,
      body: (
        <>
          {`Tracing project · its ${sourceLabel(provider)} calls are pulled in, and Error Feed watches them · `}
          {openInObserve}
        </>
      ),
      action: panelOpen
        ? null
        : {
            label: "Change project",
            disabled: !canEdit || busy,
            tooltip: denied("change the tracing project"),
            onClick: () => setPanelMode("link"),
          },
      secondary: panelOpen
        ? null
        : {
            label: "Turn off",
            disabled: !canEdit || busy,
            tooltip: denied("turn off observability"),
            onClick: () => setConfirming("turnOff"),
          },
    };
  } else {
    traces = {
      title: project.name,
      body: (
        <>
          {project.hasTraces === true
            ? "Tracing project · Error Feed watches its real calls · "
            : "Tracing project · linked · "}
          {openInObserve}
        </>
      ),
      action: panelOpen
        ? null
        : {
            label: "Change project",
            disabled: !canEdit || busy,
            tooltip: denied("change the tracing project"),
            onClick: () => setPanelMode("link"),
          },
      secondary: panelOpen
        ? null
        : {
            label: "Set up tracing",
            disabled: false,
            onClick: () => setPanelMode("setup"),
          },
      tertiary: panelOpen
        ? null
        : {
            label: "Unlink",
            disabled: !canEdit || busy,
            tooltip: denied("unlink the tracing project"),
            onClick: () => setConfirming("unlink"),
          },
    };
  }

  // One primary button for the whole card: the first undone step with an action.
  const primaryStep =
    !tracesDone && traces?.action
      ? "traces"
      : !envLoading && !envDone && !envPending
        ? "environment"
        : null;

  const viewEnvironments = () =>
    navigate(`${agentDetailPath(agent.id, "environments")}${search}`);

  const environment = envLoading
    ? {
        title: (
          <LineSkeleton
            data-testid="next-step-environment-loading"
            sx={{ width: "40%" }}
          />
        ),
        body: <LineSkeleton sx={{ width: "80%" }} />,
      }
    : envPending
      ? {
          title: `${envCount} environment${envCount === 1 ? "" : "s"} not ready yet`,
          body: `Environment · approve or finish building ${envCount === 1 ? "it" : "them"} before scenarios can run`,
          action: { label: "Review environments", onClick: viewEnvironments },
        }
      : envDone
        ? {
            title: envs.length
              ? `${envs[0].name}${envs.length > 1 ? ` +${envs.length - 1} more` : ""}`
              : `${agent.environmentCount} environment${agent.environmentCount === 1 ? "" : "s"}`,
            body: "Environment · scenarios run against simulated tools, data and callers",
            action: { label: "View environments", onClick: viewEnvironments },
          }
        : {
            title: "Build an environment",
            body: "Run scenarios against simulated tools, data and callers, and let Epoch try fixes.",
            actionNode: (
              <BuildEnvironmentButton
                agent={agent}
                canEdit={canEditRole}
                primary={primaryStep === "environment"}
              />
            ),
          };

  const copy = confirming && CONFIRM[confirming];

  return (
    <Box
      component="section"
      aria-label="Next steps"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2,
          minHeight: 40,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ typography: "m3", fontWeight: 500 }}>
          Next steps
        </Typography>
        {!isPhone && !(tracesDone && envDone) && (
          <Typography
            noWrap
            sx={{
              typography: "s2",
              color: "text.secondary",
              flex: 1,
              minWidth: 0,
            }}
          >
            Do either first; the other is here when you need it.
          </Typography>
        )}
        {(isPhone || (tracesDone && envDone)) && <Box sx={{ flex: 1 }} />}
        {!noProject && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={hideCard}
          >
            Hide
          </Button>
        )}
      </Stack>

      {noProject && (
        <Box
          data-testid="next-steps-needed-gate"
          sx={{
            px: 2,
            py: 1.25,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography
            sx={{
              typography: "s3",
              fontWeight: 600,
              color: "text.secondary",
              mb: 0.75,
            }}
          >
            Needed for Error Feed and real-call tracing · 1 left
          </Typography>
          <Stack direction="row" alignItems="center" spacing={1.25}>
            <Iconify
              icon="solar:graph-new-linear"
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                Link a tracing project
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Where its real calls land — Error Feed and Epoch find this agent
                through it. It does not need traces yet.
              </Typography>
            </Box>
            {!panelOpen && (
              <CustomTooltip
                show={!canEdit}
                title={denied("link a tracing project")}
                size="small"
                arrow
              >
                <span>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={!canEdit || busy}
                    onClick={() => setPanelMode("link")}
                  >
                    Link
                  </Button>
                </span>
              </CustomTooltip>
            )}
          </Stack>
        </Box>
      )}

      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", md: isPhone ? "1fr" : "1fr 1fr" },
          "& > *": {
            borderColor: "divider",
            borderStyle: "solid",
            borderWidth: 0,
          },
          "& > *:not(:first-of-type)": {
            borderLeftWidth: { md: 1 },
            borderTopWidth: { xs: 1, md: 0 },
          },
        }}
      >
        {traces && (
          <PathCell
            eyebrow="From real calls"
            done={tracesDone}
            primary={primaryStep === "traces"}
            testId="next-step-traces"
            {...traces}
          />
        )}
        <PathCell
          eyebrow="In simulation"
          done={envDone}
          testId="next-step-environment"
          {...environment}
        />
      </Box>

      {panelOpen && !isPhone && (
        <LinkTracingProjectPanel
          agent={agent}
          mode={panelMode}
          canEdit={canEdit}
          askedProject={askedProject}
          onModeChange={setPanelMode}
          onClose={() => {
            setPanelMode(null);
            setAskedProject(null);
          }}
        />
      )}

      <ConfirmDialog
        open={!!copy}
        onClose={() => (busy ? null : setConfirming(null))}
        closeDisabled={busy}
        title={copy ? copy.title(project?.name) : ""}
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            {copy?.body}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={busy}
            onClick={confirm}
          >
            {copy?.action}
          </Button>
        }
      />
    </Box>
  );
}

AgentNextSteps.propTypes = { agent: PropTypes.object.isRequired };
