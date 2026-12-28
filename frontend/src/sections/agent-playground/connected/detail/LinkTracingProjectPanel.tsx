import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Radio,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import {
  agentDetailQueryKey,
  fetchAgentDetailRaw,
  mapAgentDetail,
  useLinkObserveProject,
} from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  MOVE_PROJECT_WARNING,
  ProjectLinkConflict,
  isHostedPollingSource,
  observeSlugOf,
  parseProjectLinkConflict,
} from "./autoTracerCatalog";
import { MONO } from "./format";
import ObserveProjectPicker, {
  ObserveProjectOption,
} from "src/sections/common/agents/ObserveProjectPicker";
import SendTracesSetup from "./SendTracesSetup";

export interface TracingAgentSummary {
  id: string;
  name: string;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  observabilityEnabled?: boolean | null;
  observeProject?: {
    id: string;
    name: string;
    hasTraces?: boolean | null;
  } | null;
  tracingSetup?: {
    entry?: string | null;
    instrumentorPackages?: string[];
    githubWriteAccess?: boolean | null;
    githubAppConfigured?: boolean;
  } | null;
}

export interface LinkTracingProjectPanelProps {
  agent: TracingAgentSummary;
  mode: "link" | "setup";
  canEdit: boolean;
  // The project the page was opened to link: picked to begin with.
  askedProject?: ObserveProjectOption | null;
  onModeChange: (mode: "link" | "setup") => void;
  onClose: () => void;
}

function ModeOption({
  selected,
  title,
  description,
  onSelect,
  disabled = false,
}: {
  selected: boolean;
  title: string;
  description: string;
  onSelect: () => void;
  disabled?: boolean;
}) {
  return (
    <Stack
      component="label"
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{
        px: 1.5,
        py: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: selected ? "text.primary" : "divider",
        bgcolor: selected ? "action.selected" : "transparent",
        cursor: disabled ? "default" : "pointer",
      }}
    >
      <Radio
        size="small"
        name="link-tracing-project-mode"
        checked={selected}
        onChange={onSelect}
        disabled={disabled}
        sx={{ p: 0, mt: 0.25 }}
      />
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography
          sx={{
            typography: "s2",
            fontWeight: 600,
            color: disabled ? "text.disabled" : "text.primary",
          }}
        >
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {description}
        </Typography>
      </Box>
    </Stack>
  );
}

/**
 * Inline panel below the Next steps boxes on Agent Detail:
 * - mode="link": Create a new project (<slug>) or Use an existing project
 *   (grouped: unlinked first, owned-by-other apart), with 409 conflict handling
 *   and traceAI auto-tracer steps when creating a new project.
 * - mode="setup": Shows "Traces go to <project>" + "Change project" and the
 *   6-language traceAI auto-tracer setup.
 */
export default function LinkTracingProjectPanel({
  agent,
  mode,
  canEdit,
  askedProject = null,
  onModeChange,
  onClose,
}: LinkTracingProjectPanelProps) {
  const queryClient = useQueryClient();
  const { enqueueSnackbar } = useSnackbar();
  const linked = agent.observeProject ?? null;
  const first = askedProject ?? linked;
  const isHosted = isHostedPollingSource(agent.source, agent.provider);
  const defaultSlug = observeSlugOf(agent.name);

  const [choiceMode, setChoiceMode] = useState<"create" | "existing" | "none">(
    first ? "existing" : "create",
  );
  const [projectName, setProjectName] = useState(defaultSlug);
  const [picked, setPicked] = useState<ObserveProjectOption | null>(
    first ? { id: first.id, name: first.name } : null,
  );
  const [conflict, setConflict] = useState<ProjectLinkConflict | null>(null);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const link = useLinkObserveProject(agent.id, { errorHandled: true });

  useEffect(() => {
    setConflict(null);
    setSubmitError(null);
  }, [choiceMode, picked?.id, projectName, mode]);

  const effectiveProjectName =
    mode === "setup"
      ? linked?.name || defaultSlug
      : choiceMode === "create"
        ? projectName.trim() || defaultSlug
        : picked?.name || defaultSlug;

  const unlinkBlocked = isHosted && Boolean(agent.observabilityEnabled);

  const ownedByOther =
    choiceMode === "existing" &&
    picked?.linkedAgent &&
    picked.linkedAgent.id !== agent.id
      ? picked.linkedAgent
      : null;

  const submitSave = (confirmMove = false) => {
    setSubmitError(null);
    if (choiceMode === "create") {
      const desiredName = projectName.trim() || defaultSlug;
      link.mutate(
        { reserveProject: true, projectName: desiredName },
        {
          onSuccess: async () => {
            let resolvedName = desiredName;
            try {
              const raw = await queryClient.fetchQuery({
                queryKey: agentDetailQueryKey(agent.id),
                queryFn: () => fetchAgentDetailRaw(agent.id),
              });
              const mapped = raw ? mapAgentDetail(raw) : null;
              if (mapped?.observeProject?.name) {
                resolvedName = mapped.observeProject.name;
              }
            } catch {
              // Keep desiredName fallback if the follow-up detail fetch fails.
            }
            enqueueSnackbar(
              `${resolvedName} is linked — it settles when its first trace arrives.`,
              { variant: "success" },
            );
            onClose();
          },
          onError: (err) => {
            setSubmitError(
              errorMessage(err, "Couldn't create that tracing project."),
            );
          },
        },
      );
      return;
    }

    if (choiceMode === "none") {
      link.mutate(
        { projectId: null },
        {
          onSuccess: () => {
            enqueueSnackbar("Tracing project unlinked", { variant: "success" });
            onClose();
          },
          onError: (err) => {
            setSubmitError(
              errorMessage(err) || "Couldn't unlink the tracing project.",
            );
          },
        },
      );
      return;
    }

    if (!picked) return;
    link.mutate(
      { projectId: picked.id, confirmMove },
      {
        onSuccess: () => {
          enqueueSnackbar(`Linked to ${picked.name}`, { variant: "success" });
          onClose();
        },
        onError: (err) => {
          const parsed = parseProjectLinkConflict(err);
          if (parsed) {
            setConflict(parsed);
            return;
          }
          setSubmitError(
            errorMessage(err, "Couldn't link that tracing project."),
          );
        },
      },
    );
  };

  const canSave =
    canEdit &&
    !link.isPending &&
    (choiceMode === "create"
      ? Boolean(projectName.trim())
      : choiceMode === "none"
        ? Boolean(linked) && !unlinkBlocked
        : Boolean(picked) && picked?.id !== linked?.id);

  return (
    <Box
      data-testid="link-tracing-project-panel"
      sx={{
        px: 2,
        py: 2,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack spacing={2}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Typography sx={{ typography: "m3", fontWeight: 600 }}>
            {mode === "setup"
              ? "Set up tracing"
              : linked
                ? "Change tracing project"
                : "Link a tracing project"}
          </Typography>
          {mode === "setup" && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!canEdit || Boolean(agent?.managedByEnvironment)}
              onClick={() => onModeChange("link")}
            >
              Change project
            </Button>
          )}
        </Stack>

        {mode === "setup" ? (
          <>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Traces go to{" "}
              <Box
                component="span"
                sx={{ color: "text.primary", fontWeight: 600 }}
              >
                {effectiveProjectName}
              </Box>
              .
            </Typography>
            <SendTracesSetup
              projectName={effectiveProjectName}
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
            <Stack direction="row" justifyContent="flex-end">
              <Button size="small" color="inherit" onClick={onClose}>
                Close
              </Button>
            </Stack>
          </>
        ) : (
          <>
            <Box
              role="radiogroup"
              aria-label="Tracing project option"
              sx={{
                display: "grid",
                gap: 1,
                gridTemplateColumns: {
                  xs: "1fr",
                  sm: linked ? "repeat(3, 1fr)" : "1fr 1fr",
                },
              }}
            >
              <ModeOption
                selected={choiceMode === "create"}
                title="Create a new project"
                description="Reserves a tracing project now — it waits for its first trace."
                onSelect={() => setChoiceMode("create")}
              />
              <ModeOption
                selected={choiceMode === "existing"}
                title="Use an existing project"
                description="Pick the tracing project this agent already sends to."
                onSelect={() => setChoiceMode("existing")}
              />
              {linked && (
                <ModeOption
                  selected={choiceMode === "none"}
                  title="None"
                  description={
                    unlinkBlocked
                      ? "Turn off observability first. It pulls calls into this project."
                      : "Unlink it from this agent. You can link one again later."
                  }
                  disabled={unlinkBlocked}
                  onSelect={() => setChoiceMode("none")}
                />
              )}
            </Box>

            {choiceMode === "none" ? null : choiceMode === "create" ? (
              <TextField
                size="small"
                fullWidth
                label="Tracing project name"
                value={projectName}
                onChange={(e) => setProjectName(e.target.value)}
                disabled={!canEdit || link.isPending}
                helperText="Its name in Tracing. If taken, a number is added (-2)."
                inputProps={{
                  "data-testid": "tracing-project-name-input",
                  style: { fontFamily: MONO },
                }}
              />
            ) : (
              <Stack spacing={0.75}>
                <Typography
                  component="label"
                  htmlFor="inline-tracing-project-picker"
                  sx={{ typography: "s2", fontWeight: 500 }}
                >
                  Tracing project
                </Typography>
                <ObserveProjectPicker
                  id="inline-tracing-project-picker"
                  value={picked}
                  onChange={setPicked}
                  disabled={!canEdit || link.isPending}
                  enabled
                  currentAgentId={agent.id}
                  placeholder="Choose a tracing project"
                  showMoveWarning
                />
              </Stack>
            )}

            {conflict && (
              <Alert
                severity={conflict.activePoller ? "error" : "warning"}
                data-testid={
                  conflict.activePoller
                    ? "project-conflict-active-poller"
                    : "project-conflict-move-warning"
                }
                action={
                  !conflict.activePoller ? (
                    <Button
                      size="small"
                      color="inherit"
                      disabled={link.isPending}
                      onClick={() => submitSave(true)}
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

            {submitError && <Alert severity="error">{submitError}</Alert>}

            <Stack
              direction="row"
              justifyContent="flex-end"
              alignItems="center"
              spacing={1}
            >
              <Button
                size="small"
                color="inherit"
                disabled={link.isPending}
                onClick={onClose}
              >
                Cancel
              </Button>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={!canSave || Boolean(conflict?.activePoller)}
                onClick={() => submitSave(false)}
              >
                {choiceMode === "none"
                  ? "Unlink project"
                  : choiceMode === "create"
                    ? "Save project"
                    : ownedByOther
                      ? `Move ${picked?.name} here`
                      : "Save project"}
              </Button>
            </Stack>

            {!isHosted && choiceMode === "create" && (
              <Box
                sx={{
                  pt: 1.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.5 }}>
                  Then start sending traces
                </Typography>
                <Typography
                  sx={{ typography: "s3", color: "text.secondary", mb: 1.5 }}
                >
                  {`Add traceAI where the agent runs — its calls land in ${effectiveProjectName} from its next call.`}
                </Typography>
                <SendTracesSetup
                  projectName={effectiveProjectName}
                  agentId={agent.id}
                  agentKind={agent.agentKind}
                  source={agent.source}
                  provider={agent.provider}
                  entry={agent.tracingSetup?.entry}
                  instrumentorPackages={
                    agent.tracingSetup?.instrumentorPackages
                  }
                  githubWriteAccess={agent.tracingSetup?.githubWriteAccess}
                  githubAppConfigured={agent.tracingSetup?.githubAppConfigured}
                  canEdit={canEdit}
                  hasLinkedProject={false}
                />
              </Box>
            )}
          </>
        )}
      </Stack>
    </Box>
  );
}
