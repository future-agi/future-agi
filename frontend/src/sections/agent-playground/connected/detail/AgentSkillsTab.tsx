import { useMemo, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Alert, Box, Button, Link, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useAgentVersion, useChangeVersion } from "src/api/agents/agentDetail";
import { useProjectRuntimeSkills } from "src/api/skills/runtime";
import { useAuthContext } from "src/auth/hooks";
import { useSkillTracesEnabled } from "src/sections/skills/runtime/skillTracesFlag";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import { StockDensity } from "src/theme/stock-density";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import AgentTracingProjectNote from "./AgentTracingProjectNote";
import AttachLibrarySkillDialog from "./AttachLibrarySkillDialog";
import RepoSkillsSection from "./RepoSkillsSection";
import { Card, LineSkeleton, Pill } from "./bits";
import useAgentRoute from "./useAgentRoute";
import usePinnedVersions from "./usePinnedVersions";
import {
  isLibrarySkillsSupported,
  matchRuntimeSkillObserved,
  type AgentLibrarySkill,
  type RuntimeAgentSkillRow,
  type SkillsAgentSummary,
  type SkillsVersionSummary,
} from "./agentSkillsUtils";

interface ActivationObservedCardProps {
  agent: SkillsAgentSummary;
  canLinkTracingProject: boolean;
  tracesOn: boolean;
  checking: boolean;
  readFailed: boolean;
  observed: boolean;
}

// How an attached skill gets loaded, and the tracing project that would show
// it. Observed status comes only from a trace read while skill traces are on;
// with them off the card reads nothing and shows no status.
function ActivationObservedCard({
  agent,
  canLinkTracingProject,
  tracesOn,
  checking,
  readFailed,
  observed,
}: ActivationObservedCardProps) {
  const project = agent.observeProject;
  let summary = { status: "unset", label: "Unknown" };
  if (checking) {
    summary = { status: "checking", label: "Checking traces…" };
  } else if (observed) {
    summary = { status: "released", label: "Observed" };
  }

  return (
    <Card title="Activation · Observed">
      <Stack spacing={1.5} sx={{ px: 2, py: 1.5 }}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Attaching declares a library skill on this agent version; your agent
          loads it when its code fetches that label or version via the SDK or{" "}
          <Box component="code" sx={{ typography: "s3" }}>
            fagi skills
          </Box>
          .{" "}
          {tracesOn
            ? "Observed status reflects skill-load traces from the linked tracing project over the last 7 days."
            : "Skill traces are off, so observed status is not shown."}
        </Typography>

        {project ? (
          <Stack
            direction="row"
            spacing={1}
            alignItems="center"
            flexWrap="wrap"
            useFlexGap
          >
            {tracesOn && (
              <StatusBadge status={summary.status} label={summary.label} />
            )}
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {!tracesOn ? (
                <>
                  Linked tracing project:{" "}
                  <Box
                    component="span"
                    sx={{ color: "text.primary", fontWeight: 500 }}
                  >
                    {project.name}
                  </Box>
                  .
                </>
              ) : readFailed ? (
                "Could not read traces from the linked project."
              ) : (
                <>
                  Reading traces from{" "}
                  <Box
                    component="span"
                    sx={{ color: "text.primary", fontWeight: 500 }}
                  >
                    {project.name}
                  </Box>
                  .
                </>
              )}
            </Typography>
          </Stack>
        ) : (
          <Stack spacing={1.25}>
            <Stack direction="row" spacing={1} alignItems="center">
              {tracesOn && <StatusBadge status="unset" label="Unknown" />}
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                No tracing project linked yet.
              </Typography>
            </Stack>
            <AgentTracingProjectNote
              agent={agent}
              canEdit={canLinkTracingProject}
              showObservabilitySwitch={false}
            />
          </Stack>
        )}
      </Stack>
    </Card>
  );
}

export default function AgentSkillsTab() {
  const {
    agentId,
    agent: rawAgent,
    query: agentQuery,
    versionId,
    selectVersion,
  } = useAgentRoute();
  const agent = rawAgent as SkillsAgentSummary | undefined;
  const { versions } = usePinnedVersions(agentId, versionId);
  const effectiveVersionId =
    versionId || agent?.activeVersionId || versions[0]?.id || null;
  const versionQuery = useAgentVersion(agentId, effectiveVersionId);
  const version = versionQuery.data as SkillsVersionSummary | undefined;
  const changeVersion = useChangeVersion(agentId);

  const { role = "" } = useAuthContext() as { role?: string };
  const canLinkTracingProject = Boolean(
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role],
  );
  const canEdit = Boolean(
    canLinkTracingProject && !agent?.managedByEnvironment,
  );

  const [attachOpen, setAttachOpen] = useState(false);
  const [detachTarget, setDetachTarget] = useState<AgentLibrarySkill | null>(
    null,
  );

  const supported = useMemo(
    () => isLibrarySkillsSupported(agent, version),
    [agent, version],
  );

  const attachedSkills = useMemo(() => version?.librarySkills ?? [], [version]);
  const attachedSkillIds = useMemo(
    () => attachedSkills.map((item) => item.skillId),
    [attachedSkills],
  );

  const skillTracesOn: boolean = useSkillTracesEnabled();
  const runtimeQuery = useProjectRuntimeSkills({
    projectId: agent?.observeProject?.id,
    skillIds: attachedSkillIds,
    window: "7d",
    enabled: skillTracesOn && Boolean(supported && agent?.observeProject?.id),
  });

  // Evidence comes only from a read that succeeded while skill traces are on.
  // React Query keeps the last rows through a failed refetch, and rows cached
  // before the flag turned traces off must not be shown either.
  const runtimeRows = useMemo<RuntimeAgentSkillRow[]>(
    () =>
      skillTracesOn && runtimeQuery.isSuccess
        ? runtimeQuery.data?.rows || []
        : [],
    [skillTracesOn, runtimeQuery.isSuccess, runtimeQuery.data],
  );

  const viewingOlderVersion = Boolean(
    version && agent?.activeVersionId && version.id !== agent.activeVersionId,
  );
  const canMutate = Boolean(canEdit && !viewingOlderVersion);

  const handleSavedVersion = (saved: {
    id: string;
    version_number: number;
    is_active?: boolean;
  }) => {
    if (!saved?.id) return;
    if (saved.is_active) {
      if (versionId && versionId !== saved.id) {
        selectVersion(saved.id);
      }
      return;
    }
    selectVersion(saved.id);
  };

  const confirmDetach = async () => {
    if (!detachTarget) return;
    try {
      const response = await changeVersion.mutateAsync({
        kind: "skills",
        detach: [detachTarget.skillId],
      });
      const saved = response?.version;
      if (saved?.version_number != null) {
        enqueueSnackbar(
          `Saved as v${saved.version_number} — detached ${detachTarget.skillName}.`,
          { variant: "success" },
        );
        handleSavedVersion(saved);
      }
      setDetachTarget(null);
    } catch (err) {
      enqueueSnackbar(errorMessage(err) || "Could not detach this skill.", {
        variant: "error",
      });
    }
  };

  if (agentQuery.isPending) {
    return (
      <StockDensity>
        <Stack spacing={2}>
          <Card title="Library skills">
            <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
              <LineSkeleton sx={{}} width={220} />
              <LineSkeleton sx={{}} width={320} />
            </Stack>
          </Card>
        </Stack>
      </StockDensity>
    );
  }

  if (agentQuery.isError || !agent) {
    return (
      <ErrorState
        title="Could not load agent skills"
        onRetry={agentQuery.refetch}
      />
    );
  }

  if (!supported) {
    return (
      <Card title="Library skills">
        <Box sx={{ px: 2, py: 3 }}>
          <EmptyState
            title="Unsupported for this agent"
            description="Library skills can only be attached to code or upload agents. Hosted, endpoint, phone, and MCP agents manage instructions in their own platform."
            action={
              <Button
                variant="outlined"
                component={RouterLink}
                to={paths.dashboard.skills.root}
              >
                Open Skills library
              </Button>
            }
          />
        </Box>
      </Card>
    );
  }

  return (
    <Stack spacing={2} sx={{ minWidth: 0 }}>
      {viewingOlderVersion && version && (
        <Alert
          severity="info"
          action={
            agent.activeVersionId ? (
              <Button
                color="inherit"
                size="small"
                onClick={() => selectVersion(agent.activeVersionId!)}
              >
                View current version
              </Button>
            ) : undefined
          }
        >
          Viewing v{version.number}. Switch to the current version to attach or
          detach library skills.
        </Alert>
      )}

      {agent.managedByEnvironment && (
        <Alert severity="info">
          An environment manages this agent. Library skills are read-only here.
        </Alert>
      )}

      <Card
        title={
          <Stack direction="row" spacing={1} alignItems="center">
            <span>Library skills</span>
            {!versionQuery.isPending && <Pill>{attachedSkills.length}</Pill>}
          </Stack>
        }
        action={
          <Stack direction="row" spacing={1} alignItems="center">
            <Button
              size="small"
              variant="outlined"
              component={RouterLink}
              to={paths.dashboard.skills.root}
            >
              Open Skills
            </Button>
            {canMutate && (
              <Button
                size="small"
                variant="contained"
                color="primary"
                onClick={() => setAttachOpen(true)}
                disabled={!effectiveVersionId}
              >
                Attach skill
              </Button>
            )}
          </Stack>
        }
      >
        {versionQuery.isPending && (
          <StockDensity>
            <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
              <LineSkeleton sx={{}} width={200} />
              <LineSkeleton sx={{}} width={280} />
            </Stack>
          </StockDensity>
        )}

        {!versionQuery.isPending && versionQuery.isError && (
          <Box sx={{ px: 2, py: 2 }}>
            <ErrorState
              title="Could not load attached skills"
              onRetry={versionQuery.refetch}
            />
          </Box>
        )}

        {!versionQuery.isPending &&
          !versionQuery.isError &&
          attachedSkills.length === 0 && (
            <Box sx={{ px: 2, py: 3 }}>
              <EmptyState
                title="No library skills attached"
                description="Attach a published skill from your workspace library to declare it on this agent version."
                action={
                  canMutate ? (
                    <Button
                      variant="contained"
                      color="primary"
                      size="small"
                      onClick={() => setAttachOpen(true)}
                      disabled={!effectiveVersionId}
                    >
                      Attach skill
                    </Button>
                  ) : undefined
                }
              />
            </Box>
          )}

        {!versionQuery.isPending &&
          !versionQuery.isError &&
          attachedSkills.length > 0 && (
            <Stack
              divider={
                <Box sx={{ borderTop: "1px solid", borderColor: "divider" }} />
              }
            >
              {attachedSkills.map((item) => {
                const observedMatch = agent.observeProject
                  ? matchRuntimeSkillObserved(item, runtimeRows)
                  : { observed: false, loadedVersion: null, loadCount: null };
                const runtimeStatus = !agent.observeProject
                  ? { status: "unset", label: "Unknown" }
                  : runtimeQuery.isPending
                    ? { status: "checking", label: "Checking…" }
                    : observedMatch.observed
                      ? {
                          status: "released",
                          label:
                            observedMatch.loadedVersion != null
                              ? `Observed · v${observedMatch.loadedVersion}`
                              : "Observed",
                        }
                      : { status: "unset", label: "Unknown" };
                const runtimeBadge = skillTracesOn ? (
                  <StatusBadge
                    status={runtimeStatus.status}
                    label={runtimeStatus.label}
                  />
                ) : null;

                return (
                  <Stack
                    key={item.id}
                    direction={{ xs: "column", sm: "row" }}
                    alignItems={{ xs: "flex-start", sm: "center" }}
                    justifyContent="space-between"
                    spacing={1.5}
                    sx={{ px: 2, py: 1.5 }}
                  >
                    <Stack spacing={0.5} sx={{ minWidth: 0, flex: 1 }}>
                      <Stack
                        direction="row"
                        spacing={1}
                        alignItems="center"
                        flexWrap="wrap"
                        useFlexGap
                      >
                        <Link
                          component={RouterLink}
                          to={paths.dashboard.skills.detail(item.skillId)}
                          underline="hover"
                          color="text.primary"
                          sx={{ typography: "s1", fontWeight: 500 }}
                        >
                          {item.skillName}
                        </Link>
                        <Pill tone="primary">{item.display}</Pill>
                        {runtimeBadge}
                      </Stack>
                      {item.skillDescription && (
                        <Typography
                          sx={{ typography: "s3", color: "text.secondary" }}
                          noWrap
                        >
                          {item.skillDescription}
                        </Typography>
                      )}
                    </Stack>

                    {canMutate && (
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        onClick={() => setDetachTarget(item)}
                        disabled={changeVersion.isPending}
                        sx={{ flexShrink: 0 }}
                      >
                        Detach
                      </Button>
                    )}
                  </Stack>
                );
              })}
            </Stack>
          )}
      </Card>

      {/* A disabled read still reports isPending, so status flags count only
          while skill traces are on. */}
      <ActivationObservedCard
        agent={agent}
        canLinkTracingProject={canLinkTracingProject}
        tracesOn={skillTracesOn}
        checking={skillTracesOn && runtimeQuery.isPending}
        readFailed={skillTracesOn && runtimeQuery.isError}
        observed={runtimeRows.length > 0}
      />

      <RepoSkillsSection
        agentId={agent.id}
        versionId={effectiveVersionId}
        versionSource={version?.source}
        canEdit={canEdit}
      />

      {canMutate && (
        <AttachLibrarySkillDialog
          open={attachOpen}
          onClose={() => setAttachOpen(false)}
          agentId={agent.id}
          attachedSkills={attachedSkills}
          onSaved={handleSavedVersion}
        />
      )}

      <ConfirmDialog
        open={Boolean(detachTarget)}
        onClose={() => {
          if (!changeVersion.isPending) setDetachTarget(null);
        }}
        title={
          detachTarget ? `Detach ${detachTarget.skillName}?` : "Detach skill?"
        }
        content="Detaching saves a new agent version without modifying your code. Earlier versions keep their recorded skill list."
        action={
          <Button
            variant="contained"
            color="error"
            onClick={confirmDetach}
            disabled={changeVersion.isPending}
          >
            {changeVersion.isPending ? "Detaching…" : "Detach"}
          </Button>
        }
      />
    </Stack>
  );
}
