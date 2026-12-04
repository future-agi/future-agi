import { useMemo, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { Alert, Box, Button, Link, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useAgentVersion, useChangeVersion } from "src/api/agents/agentDetail";
import { useRuntimeAgent } from "src/api/skills/runtime";
import { useAuthContext } from "src/auth/hooks";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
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
  const effectiveVersionId = versionId || versions[0]?.id || null;
  const versionQuery = useAgentVersion(agentId, effectiveVersionId);
  const version = versionQuery.data as SkillsVersionSummary | undefined;
  const changeVersion = useChangeVersion(agentId);

  const { role = "" } = useAuthContext() as { role?: string };
  const canEdit = Boolean(
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role],
  );

  const [attachOpen, setAttachOpen] = useState(false);
  const [detachTarget, setDetachTarget] = useState<AgentLibrarySkill | null>(
    null,
  );

  const supported = useMemo(
    () => isLibrarySkillsSupported(agent, version),
    [agent, version],
  );

  const runtimeQuery = useRuntimeAgent({
    projectId: agent?.observeProject?.id,
    service: "",
    agent: agent?.name || "",
    window: "7d",
    from: undefined,
    to: undefined,
    cursor: undefined,
    enabled: Boolean(supported && agent?.observeProject?.id),
  });

  const runtimeRows = useMemo(
    () => (runtimeQuery.data?.rows || []) as RuntimeAgentSkillRow[],
    [runtimeQuery.data],
  );

  const attachedSkills = useMemo(() => version?.librarySkills ?? [], [version]);

  const viewingOlderVersion = Boolean(
    version && agent?.activeVersionId && version.id !== agent.activeVersionId,
  );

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
      <Stack spacing={2}>
        <Card title="Library skills">
          <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
            <LineSkeleton sx={{}} width={220} />
            <LineSkeleton sx={{}} width={320} />
          </Stack>
        </Card>
      </Stack>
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
        <Alert severity="info">
          Viewing v{version.number}. Attaching or detaching saves a new version
          from your current version.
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
            {canEdit && (
              <Button
                size="small"
                variant="contained"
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
          <Stack spacing={1} sx={{ px: 2, py: 1.5 }}>
            <LineSkeleton sx={{}} width={200} />
            <LineSkeleton sx={{}} width={280} />
          </Stack>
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
                  canEdit ? (
                    <Button
                      variant="contained"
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
                        <StatusBadge
                          status={runtimeStatus.status}
                          label={runtimeStatus.label}
                        />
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

                    {canEdit && (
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

      <Card title="Activation · Observed">
        <Stack spacing={1.5} sx={{ px: 2, py: 1.5 }}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            Attaching a library skill declares it on this agent version. Runtime
            delivery is coming soon; Observed status comes from{" "}
            <Box component="code" sx={{ typography: "s3" }}>
              fi.skill.load
            </Box>{" "}
            traces over the last 7 days.
          </Typography>

          {!agent.observeProject ? (
            <Stack spacing={1.25}>
              <Stack direction="row" spacing={1} alignItems="center">
                <StatusBadge status="unset" label="Unknown" />
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                  No tracing project linked yet.
                </Typography>
              </Stack>
              <AgentTracingProjectNote
                agent={agent}
                canEdit={canEdit}
                showObservabilitySwitch={false}
              />
            </Stack>
          ) : (
            <Stack
              direction="row"
              spacing={1}
              alignItems="center"
              flexWrap="wrap"
              useFlexGap
            >
              <StatusBadge
                status={
                  runtimeQuery.isPending
                    ? "checking"
                    : runtimeRows.length > 0
                      ? "released"
                      : "unset"
                }
                label={
                  runtimeQuery.isPending
                    ? "Checking traces…"
                    : runtimeRows.length > 0
                      ? "Observed"
                      : "Unknown"
                }
              />
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Reading traces from{" "}
                <Box
                  component="span"
                  sx={{ color: "text.primary", fontWeight: 500 }}
                >
                  {agent.observeProject.name}
                </Box>
                .
              </Typography>
            </Stack>
          )}
        </Stack>
      </Card>

      <RepoSkillsSection
        agentId={agent.id}
        versionId={effectiveVersionId}
        versionSource={version?.source}
        canEdit={canEdit}
      />

      {canEdit && (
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
        content="Detaching saves a new agent version on the same commit. Earlier versions keep their recorded skill list."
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
