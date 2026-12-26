import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Radio,
  Stack,
  Switch,
  TextField,
  Typography,
} from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";
import {
  MOVE_PROJECT_WARNING,
  ObserveProjectOption,
  ProjectLinkConflict,
  RawObserveProject,
  TracingProjectSelection,
  mapObserveProjectOptions,
  observeSlugOf,
} from "src/sections/agent-playground/connected/detail/autoTracerCatalog";
import ObserveProjectPicker from "src/sections/agent-playground/connected/detail/ObserveProjectPicker";
import { MONO } from "src/sections/agent-playground/connected/detail/format";

export type { TracingProjectSelection };

function ChoiceCard({
  selected,
  title,
  description,
  onSelect,
}: {
  selected: boolean;
  title: string;
  description: string;
  onSelect: () => void;
}) {
  return (
    <Stack
      component="label"
      direction="row"
      spacing={1}
      alignItems="flex-start"
      sx={{
        px: 1.5,
        py: 1,
        borderRadius: 1,
        border: "1px solid",
        borderColor: selected ? "text.primary" : "divider",
        bgcolor: selected ? "action.selected" : "transparent",
        cursor: "pointer",
      }}
    >
      <Radio
        size="small"
        name="connect-tracing-project-mode"
        checked={selected}
        onChange={onSelect}
        sx={{ p: 0, mt: 0.25 }}
      />
      <Box sx={{ minWidth: 0, flex: 1 }}>
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {title}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {description}
        </Typography>
      </Box>
    </Stack>
  );
}

function ConflictBanner({
  conflict,
  busy,
  onConfirmMove,
}: {
  conflict: ProjectLinkConflict | null | undefined;
  busy?: boolean;
  onConfirmMove?: () => void;
}) {
  if (!conflict) return null;
  return (
    <Alert
      severity={conflict.activePoller ? "error" : "warning"}
      data-testid={
        conflict.activePoller
          ? "connect-project-conflict-active-poller"
          : "connect-project-conflict-move"
      }
      action={
        !conflict.activePoller && onConfirmMove ? (
          <Button
            size="small"
            color="inherit"
            disabled={busy}
            onClick={onConfirmMove}
          >
            Move project here
          </Button>
        ) : undefined
      }
    >
      {conflict.activePoller
        ? conflict.message
        : `${conflict.linkedAgent?.name || "Another agent"} uses this tracing project. ${MOVE_PROJECT_WARNING}`}
    </Alert>
  );
}

function ProjectEditor({
  agentName,
  value,
  onChange,
  disabled,
  allowNone = true,
}: {
  agentName: string;
  value: TracingProjectSelection;
  onChange: (next: TracingProjectSelection) => void;
  disabled?: boolean;
  allowNone?: boolean;
}) {
  const isNone = value.mode === "none";
  const isCreate = !isNone && value.mode !== "existing";
  const slug = agentName.trim() ? observeSlugOf(agentName) : "";
  const pickedOption: ObserveProjectOption | null =
    !isCreate && value.projectId
      ? {
          id: value.projectId,
          name: value.existingName || value.projectId,
        }
      : null;

  return (
    <Stack
      spacing={1.5}
      sx={{
        px: 1.5,
        py: 1.5,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Box
        role="radiogroup"
        aria-label="Tracing project mode"
        sx={{
          display: "grid",
          gap: 1,
          gridTemplateColumns: {
            xs: "1fr",
            sm: allowNone ? "repeat(3, 1fr)" : "1fr 1fr",
          },
        }}
      >
        <ChoiceCard
          selected={isCreate}
          title="Create a new project"
          description="Named after the agent unless you enter another name."
          onSelect={() =>
            onChange({
              mode: "create",
              projectName: value.projectName || "",
            })
          }
        />
        <ChoiceCard
          selected={value.mode === "existing"}
          title="Use an existing project"
          description="Pick a tracing project from Tracing."
          onSelect={() =>
            onChange({
              mode: "existing",
              projectId: value.projectId || null,
              existingName: value.existingName,
            })
          }
        />
        {allowNone && (
          <ChoiceCard
            selected={isNone}
            title="No tracing project"
            description="Connect without one. You can link one later."
            onSelect={() =>
              onChange({
                mode: "none",
                projectName: value.projectName,
                projectId: value.projectId,
                existingName: value.existingName,
              })
            }
          />
        )}
      </Box>

      {isNone ? null : isCreate ? (
        <TextField
          size="small"
          fullWidth
          disabled={disabled}
          value={value.projectName ?? ""}
          onChange={(e) =>
            onChange({
              mode: "create",
              projectName: e.target.value,
            })
          }
          placeholder={slug || "Named after the agent"}
          helperText="The tracing project's name in Tracing. Leave blank to use the default."
          inputProps={{
            "aria-label": "New tracing project name",
            "data-testid": "connect-tracing-project-name",
            style: { fontFamily: MONO },
          }}
        />
      ) : (
        <ObserveProjectPicker
          id="connect-existing-tracing-project"
          value={pickedOption}
          enabled
          disabled={disabled}
          placeholder="Choose a tracing project"
          showMoveWarning
          onChange={(opt) =>
            onChange({
              mode: "existing",
              projectId: opt?.id ?? null,
              existingName: opt?.name,
            })
          }
        />
      )}
    </Stack>
  );
}

export interface ConnectTracingProjectLineProps {
  agentName?: string;
  agentKind?: "code" | "livekit" | "endpoint";
  instrumentation?: "traceai" | "opentelemetry" | "none" | null;
  value: TracingProjectSelection;
  onChange: (next: TracingProjectSelection) => void;
  prefillProjectId?: string | null;
  prefillProjectName?: string | null;
  disabled?: boolean;
  conflict?: ProjectLinkConflict | null;
  busy?: boolean;
  onConfirmMove?: () => void;
}

/**
 * Compact Tracing project row rendered just above Run preflight (or Connect agent)
 * across GitHub, Upload, LiveKit, and Phone connect flows.
 */
export default function ConnectTracingProjectLine({
  agentName = "",
  agentKind = "code",
  instrumentation = "none",
  value,
  onChange,
  prefillProjectId = null,
  prefillProjectName = null,
  disabled = false,
  conflict = null,
  busy = false,
  onConfirmMove,
}: ConnectTracingProjectLineProps) {
  const [open, setOpen] = useState(false);

  const needsLookup = Boolean(
    open || value.mode === "existing" || prefillProjectId,
  );
  const projectList = useQuery({
    queryKey: ["project-list-observe"],
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    retry: false,
    enabled: needsLookup,
  });

  const options = useMemo(
    () =>
      mapObserveProjectOptions(
        projectList.data as RawObserveProject[] | undefined,
        null,
      ),
    [projectList.data],
  );

  const resolvedExistingName = useMemo(() => {
    if (value.mode !== "existing" || !value.projectId) return null;
    const match = options.find((o) => o.id === value.projectId);
    if (match) return match.name;
    if (value.existingName) return value.existingName;
    if (prefillProjectId === value.projectId && prefillProjectName) {
      return prefillProjectName;
    }
    return value.projectId;
  }, [options, value, prefillProjectId, prefillProjectName]);

  const slug = agentName.trim() ? observeSlugOf(agentName) : null;
  const slugTarget = slug ? (
    <Box
      component="span"
      sx={{ fontFamily: MONO, fontWeight: 600, color: "text.primary" }}
    >
      {slug}
    </Box>
  ) : null;
  const newTarget = slugTarget ? (
    <>a new project, {slugTarget}</>
  ) : (
    <>
      a{" "}
      <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
        new project named after the agent
      </Box>
    </>
  );

  let summary;
  if (value.mode === "none") {
    summary = "None. You can link one later from the agent's page.";
  } else if (value.mode === "existing" && value.projectId) {
    summary = (
      <>
        Traces go to{" "}
        <Box
          component="span"
          sx={{ fontFamily: MONO, fontWeight: 600, color: "text.primary" }}
        >
          {resolvedExistingName}
        </Box>
        {prefillProjectId === value.projectId
          ? ", pre-selected for this connection."
          : ", the project it already sends to."}
      </>
    );
  } else if (value.mode === "existing") {
    summary = "Pick the tracing project its traces already land in.";
  } else if (value.projectName?.trim()) {
    summary = (
      <>
        Traces go to a new project,{" "}
        <Box
          component="span"
          sx={{ fontFamily: MONO, fontWeight: 600, color: "text.primary" }}
        >
          {value.projectName.trim()}
        </Box>
        . It settles when its first trace arrives.
      </>
    );
  } else if (agentKind === "livekit" || agentKind === "endpoint") {
    summary = <>Traces go to {newTarget}, or pick an existing project.</>;
  } else if (instrumentation === "traceai") {
    summary = slugTarget ? (
      <>
        Its code already uses traceAI. Pick the project it sends to, or create a
        new one, {slugTarget}.
      </>
    ) : (
      <>
        Its code already uses traceAI. Pick the project it sends to, or create{" "}
        {newTarget}.
      </>
    );
  } else if (instrumentation === "opentelemetry") {
    summary = (
      <>
        Its code uses OpenTelemetry. To see its traces here, send them to{" "}
        {slugTarget ?? newTarget}, or pick an existing project.
      </>
    );
  } else {
    summary = (
      <>
        Its code doesn&apos;t send traces yet. Add traceAI and they go to{" "}
        {newTarget}.
      </>
    );
  }

  return (
    <Box
      data-testid="connect-tracing-project-line"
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
        spacing={1.25}
        sx={{ px: 1.5, py: 1.125 }}
      >
        <Iconify
          icon="solar:graph-new-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            <Box
              component="span"
              sx={{ fontWeight: 600, color: "text.primary" }}
            >
              Tracing project
            </Box>
            {" · "}
            {summary}
          </Typography>
        </Box>
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          disabled={disabled}
          onClick={() => setOpen((prev) => !prev)}
          sx={{ flexShrink: 0 }}
        >
          {open ? "Done" : "Change"}
        </Button>
      </Stack>

      {open && (
        <ProjectEditor
          agentName={agentName}
          value={value}
          onChange={onChange}
          disabled={disabled}
        />
      )}

      {conflict && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <ConflictBanner
            conflict={conflict}
            busy={busy}
            onConfirmMove={onConfirmMove}
          />
        </Box>
      )}
    </Box>
  );
}

export interface HostedObservabilityRowProps {
  agentName?: string;
  observabilityEnabled: boolean;
  /** This deployment does not let call import be turned on. */
  importUnavailable?: boolean;
  onObservabilityChange: (enabled: boolean) => void;
  value: TracingProjectSelection;
  onChange: (next: TracingProjectSelection) => void;
  prefillProjectId?: string | null;
  prefillProjectName?: string | null;
  disabled?: boolean;
  conflict?: ProjectLinkConflict | null;
  busy?: boolean;
  onConfirmMove?: () => void;
}

/**
 * Hosted platform (Vapi / Retell) "Enable observability" row (Flow A #5):
 * The tracing project is created when connecting whether the switch is on or off;
 * turning the switch on decides whether calls are pulled in immediately.
 */
export function HostedObservabilityRow({
  agentName = "",
  observabilityEnabled,
  importUnavailable = false,
  onObservabilityChange,
  value,
  onChange,
  prefillProjectId = null,
  prefillProjectName = null,
  disabled = false,
  conflict = null,
  busy = false,
  onConfirmMove,
}: HostedObservabilityRowProps) {
  const [editingProject, setEditingProject] = useState(false);

  const needsLookup = Boolean(
    editingProject || value.mode === "existing" || prefillProjectId,
  );
  const projectList = useQuery({
    queryKey: ["project-list-observe"],
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    retry: false,
    enabled: needsLookup,
  });

  const options = useMemo(
    () =>
      mapObserveProjectOptions(
        projectList.data as RawObserveProject[] | undefined,
        null,
      ),
    [projectList.data],
  );

  const hasTypedName = Boolean(agentName.trim() || value.projectName?.trim());
  const slug = agentName.trim() ? observeSlugOf(agentName) : "";
  const projectLabel = useMemo(() => {
    if (value.mode === "existing" && value.projectId) {
      const match = options.find((o) => o.id === value.projectId);
      return (
        match?.name ||
        value.existingName ||
        (prefillProjectId === value.projectId ? prefillProjectName : null) ||
        value.projectId
      );
    }
    return value.projectName?.trim() || slug;
  }, [options, value, prefillProjectId, prefillProjectName, slug]);

  const isExisting = value.mode === "existing" && Boolean(value.projectId);
  const noProject = !observabilityEnabled && value.mode === "none";
  const changeObservability = (enabled: boolean) => {
    if (enabled && value.mode === "none") {
      onChange({ mode: "create", projectName: value.projectName || "" });
    }
    onObservabilityChange(enabled);
  };

  return (
    <Box
      data-testid="hosted-observability-row"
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
        spacing={1.25}
        sx={{ px: 1.5, py: 1.25 }}
      >
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            Enable observability
          </Typography>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            {noProject ? (
              "Off. No tracing project is linked. You can link one and turn observability on later."
            ) : observabilityEnabled ? (
              isExisting || hasTypedName ? (
                <>
                  {"Pull its production calls into tracing project "}
                  <Box
                    component="span"
                    sx={{
                      fontFamily: MONO,
                      fontWeight: 600,
                      color: "text.primary",
                    }}
                  >
                    {projectLabel}
                  </Box>
                  {isExisting ? "." : " — created when you connect."}
                </>
              ) : (
                "Pull its production calls into a new tracing project named after this agent, created when you connect."
              )
            ) : isExisting || hasTypedName ? (
              <>
                {"Off — tracing project "}
                <Box
                  component="span"
                  sx={{
                    fontFamily: MONO,
                    fontWeight: 600,
                    color: "text.primary",
                  }}
                >
                  {projectLabel}
                </Box>
                {isExisting
                  ? " is linked when you connect. Turn observability on later to pull calls in."
                  : " is still created when you connect. Turn observability on later to pull calls in."}
              </>
            ) : (
              "Off. A new tracing project named after this agent is still created when you connect. Turn observability on later to pull calls in."
            )}
          </Typography>
          {importUnavailable && (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              Provider-import observability is unavailable on this deployment.
              Enable COLLECTOR_SERVICE_GRANTS_ENABLED=true in the backend
              environment to pull calls into Observe.
            </Typography>
          )}
        </Box>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={disabled}
          onClick={() => setEditingProject((prev) => !prev)}
          sx={{ flexShrink: 0 }}
        >
          {editingProject ? "Done" : "Change project"}
        </Button>
        <Switch
          size="small"
          checked={observabilityEnabled}
          disabled={disabled || importUnavailable}
          onChange={(e) => changeObservability(e.target.checked)}
          inputProps={{ "aria-label": "Enable observability" }}
        />
      </Stack>

      {editingProject && (
        <ProjectEditor
          agentName={agentName}
          value={value}
          onChange={onChange}
          disabled={disabled}
          allowNone={!observabilityEnabled}
        />
      )}

      {conflict && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <ConflictBanner
            conflict={conflict}
            busy={busy}
            onConfirmMove={onConfirmMove}
          />
        </Box>
      )}
    </Box>
  );
}
