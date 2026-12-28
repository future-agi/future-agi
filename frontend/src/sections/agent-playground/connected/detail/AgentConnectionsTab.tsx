import React, { useEffect, useMemo, useState } from "react";
import { format } from "date-fns";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import { useSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  toVersion,
  useAgentEnvironments,
  useAgentVersion,
  useChangeVersion,
  useDeleteAgent,
  useEditAgentConnection,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { paths } from "src/routes/paths";
import PlatformLogo from "src/sections/simulate/environments/components/PlatformLogo";
import { PLATFORM_LOGOS } from "src/sections/simulate/environments/components/platformLogos";
import { noCodeChangesLabel } from "src/sections/common/agents/versionLabels";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { CONNECTED_AGENTS_PATH } from "../../agentsTabs";
import {
  isProviderSource,
  isTestedByEnvironment,
  sourceLabel,
} from "src/sections/common/agents/connectedAgentLabels";
import AddVersionDialog from "./AddVersionDialog";
import { deleteBlockedReason } from "./agentDelete";
import { agentDetailPath } from "./agentDetailTabs";
import {
  ConnectionAgent,
  ConnectionVersion,
  connectionCategoryOf,
  currentHostedMaskedKey,
  currentHostedTargetId,
  isHostedPlatformAgent,
  isLiveKitProvider,
  isValidEndpointUrl,
  normalizePlatformId,
  providerDisplayName,
} from "./agentConnections";
import {
  TRACEAI_DOCS_URL,
  isCodeAgentKind,
  isHostedPollingSource,
  simulationTracesCopy,
} from "./autoTracerCatalog";
import { Card, LineSkeleton, Pill } from "./bits";
import { MONO, ago, effectiveSourceCheckedAt, syncedText } from "./format";
import LinkTracingProjectPanel from "./LinkTracingProjectPanel";
import MoveAgentDialog from "./MoveAgentDialog";
import { newVersionAction } from "./newVersionAction";
import ObservabilityToggle from "./ObservabilityToggle";
import { observeProjectPath } from "./observeProject";
import SyncAgentDialog from "./SyncAgentDialog";
import UploadVersionDialog from "./UploadVersionDialog";
import useAgentRoute from "./useAgentRoute";
import VoiceCredentialsDialog from "./VoiceCredentialsDialog";

type VersionWithStatus = ConnectionVersion & {
  check?: string | null;
  createdAt?: string | null;
};

interface KvRowProps {
  label: string;
  children: React.ReactNode;
  action?: React.ReactNode;
  testId?: string;
}

function KvRow({ label, children, action, testId }: KvRowProps) {
  return (
    <Stack
      direction={{ xs: "column", sm: "row" }}
      alignItems={{ xs: "flex-start", sm: "center" }}
      spacing={{ xs: 0.75, sm: 2 }}
      data-testid={testId}
      sx={{
        px: 2,
        py: 1.25,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none" },
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.subtitle",
          width: { sm: 150 },
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0 }}>{children}</Box>
      {action && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ flexShrink: 0 }}
        >
          {action}
        </Stack>
      )}
    </Stack>
  );
}

function ConnectionsSkeleton() {
  return (
    <Stack spacing={3} data-testid="connections-skeleton">
      <Card title="How we reach it">
        {[180, 140, 120].map((w) => (
          <Box
            key={w}
            sx={{
              px: 2,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
              "&:first-of-type": { borderTop: "none" },
            }}
          >
            <LineSkeleton width={w} />
          </Box>
        ))}
      </Card>
      <Card title="Tracing project">
        <Box sx={{ px: 2, py: 1.25 }}>
          <LineSkeleton width={200} />
        </Box>
      </Card>
    </Stack>
  );
}

const formatConnectedDate = (iso?: string | null): string => {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  return `${format(date, "MMM d, yyyy")} · ${ago(iso)}`;
};

const stripProtocol = (repo?: string | null): string =>
  repo ? repo.replace(/^https?:\/\//, "") : "";

/**
 * Connections tab on the connected-agent detail page:
 * - How we reach it (reach row per agent type, masked write-only key + Replace
 *   key, endpoint URL inline Edit, and Move… for hosted platform agents)
 * - Source and sync (Sync now / Upload new version / Add version)
 * - Tracing project (link, change, setup, Open in Observe, View issues)
 * - Delete agent (disabled while environments use it, naming every blocker)
 */
export default function AgentConnectionsTab() {
  const { agentId, agent: rawAgent, versionId } = useAgentRoute();
  const navigate = useNavigate();
  const { search } = useLocation();
  const { enqueueSnackbar } = useSnackbar();
  const { role } = useAuthContext();

  const agent = (rawAgent ?? null) as ConnectionAgent | null;
  const versionQuery = useAgentVersion(agentId, versionId);
  const version = (versionQuery.data ?? null) as VersionWithStatus | null;
  const versionsList = useAgentDefinitionVersions({
    selectedAgentId: agent && !versionId ? agentId : undefined,
    refetchInterval: undefined,
  });
  const newestVersion = useMemo(() => {
    const first = (versionsList.data?.pages?.[0]?.results ?? []).map(
      toVersion,
    ) as VersionWithStatus[];
    return first.find((v) => v.check !== "discarded") ?? null;
  }, [versionsList.data]);
  const displayVersion = version ?? newestVersion;
  const environmentsQuery = useAgentEnvironments(agentId);
  const environments = (environmentsQuery.data ?? []) as Array<{
    id: string;
    name: string;
  }>;

  const change = useChangeVersion(agentId);
  const editConnection = useEditAgentConnection(agentId);
  const deleteAgent = useDeleteAgent(agentId);

  const canUpdate = Boolean(
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role],
  );
  const canDelete = Boolean(
    RolePermission.SIMULATION_AGENT[PERMISSIONS.DELETE][role],
  );

  const [replacingKey, setReplacingKey] = useState(false);
  const [moving, setMoving] = useState(false);
  const [addingVersion, setAddingVersion] = useState(false);
  const [tracingPanelMode, setTracingPanelMode] = useState<
    "link" | "setup" | null
  >(null);
  const [confirmDelete, setConfirmDelete] = useState(false);

  // Endpoint inline URL edit (D10)
  const [editingEndpoint, setEditingEndpoint] = useState(false);
  const [endpointDraft, setEndpointDraft] = useState("");
  const [endpointKey, setEndpointKey] = useState("");
  const [endpointError, setEndpointError] = useState<string | null>(null);

  useEffect(() => {
    setReplacingKey(false);
    setMoving(false);
    setAddingVersion(false);
    setTracingPanelMode(null);
    setConfirmDelete(false);
    setEditingEndpoint(false);
    setEndpointKey("");
    setEndpointError(null);
  }, [agentId]);

  if (!agent) {
    return <ConnectionsSkeleton />;
  }

  const category = connectionCategoryOf(agent);
  const isHosted = isHostedPlatformAgent(agent);
  const isCode = isCodeAgentKind(agent.agentKind, agent.source);
  const isPollingHosted = isHostedPollingSource(agent.source, agent.provider);
  const managed = Boolean(agent.managedByEnvironment);
  const canEditConnection = canUpdate && !managed;
  const editLockedReason = !canUpdate
    ? "You don't have permission to edit this agent."
    : managed
      ? `Managed by ${agent.managedBy?.name || "an environment"}. Change its connection from there.`
      : null;

  const providerKey = agent.provider || agent.source || "";
  const platformId = normalizePlatformId(agent.provider, agent.source);
  const platformName = providerDisplayName(providerKey);
  const platformLogo = PLATFORM_LOGOS[platformId];
  const hostedTargetId = currentHostedTargetId(agent, displayVersion);
  const maskedKey = currentHostedMaskedKey(agent, displayVersion);
  const livekitUrl =
    agent.livekitUrl || displayVersion?.config?.livekit_url || null;
  const lastCheckedAt = effectiveSourceCheckedAt(agent, {
    version: displayVersion,
  });

  const nextAction = newVersionAction(agent);
  const syncCopy =
    nextAction.kind === "sync"
      ? `Syncs from ${sourceLabel(agent.source)} — a change is saved as a new version.`
      : nextAction.kind === "upload"
        ? "Read once from the upload — upload a new folder to save the next version."
        : nextAction.kind === "edit"
          ? "We can't read this agent from where it runs — record changes as a new version."
          : "Can't be synced automatically — save prompt changes as a new version.";

  const handleSync = () => {
    change.mutate(
      { kind: "sync" },
      {
        onSuccess: (data: {
          up_to_date?: boolean;
          version?: {
            version_name_display?: string;
            no_code_changes_from?: number | null;
          };
        }) => {
          const label = data?.version?.version_name_display || "This version";
          const current = isProviderSource(agent.source)
            ? `${label} already matches what's on ${sourceLabel(agent.source)}`
            : `${label} is already at the latest commit`;
          const unchanged = noCodeChangesLabel(
            data?.version?.no_code_changes_from,
          );
          enqueueSnackbar(
            data?.up_to_date
              ? current
              : `${label} created; it is being checked${
                  unchanged ? `. ${unchanged}` : ""
                }`,
            { variant: data?.up_to_date ? "info" : "success" },
          );
        },
        onError: (err) =>
          enqueueSnackbar(errorMessage(err), { variant: "error" }),
      },
    );
  };

  const startEndpointEdit = () => {
    setEndpointDraft(agent.websocketUrl || "");
    setEndpointKey("");
    setEndpointError(null);
    setEditingEndpoint(true);
  };

  const saveEndpointEdit = () => {
    const trimmed = endpointDraft.trim();
    if (!isValidEndpointUrl(trimmed)) {
      setEndpointError("Enter a valid http:// or https:// endpoint URL.");
      return;
    }
    setEndpointError(null);
    const key = endpointKey.trim();
    editConnection.mutate(
      { websocket_url: trimmed, ...(key ? { api_key: key } : {}) },
      {
        onSuccess: () => {
          enqueueSnackbar("Endpoint URL saved.", { variant: "success" });
          setEditingEndpoint(false);
          setEndpointKey("");
        },
        onError: (err) => {
          setEndpointError(
            errorMessage(err) || "Couldn't save the endpoint URL.",
          );
        },
      },
    );
  };

  const handleDelete = () => {
    deleteAgent.mutate(undefined, {
      onSuccess: () => {
        enqueueSnackbar(`${agent.name} deleted`, { variant: "success" });
        navigate(CONNECTED_AGENTS_PATH);
      },
      onError: (err) =>
        enqueueSnackbar(errorMessage(err) || "Couldn't delete this agent", {
          variant: "error",
        }),
    });
  };

  const observe = agent.observeProject ?? null;
  const tracingPending = observe?.hasTraces === false;
  const tracingStatusText = !observe
    ? null
    : tracingPending
      ? "waiting for its first trace"
      : isPollingHosted && agent.observabilityEnabled
        ? "linked through its call logs"
        : "linked";

  const deleteBlocked = deleteBlockedReason(agent, environments);
  const testedByEnvs = isTestedByEnvironment(agent);

  const callSummaryParts = [
    typeof agent.inbound === "boolean"
      ? agent.inbound
        ? "Inbound"
        : "Outbound"
      : null,
    typeof agent.targetSpeaksFirst === "boolean"
      ? agent.targetSpeaksFirst
        ? "Agent speaks first"
        : "Caller speaks first"
      : null,
  ].filter(Boolean);

  const reachContent = (() => {
    if (category === "hosted") {
      return (
        <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
          {platformLogo && <PlatformLogo id={platformId} name={platformName} />}
          <Typography sx={{ typography: "s1", fontWeight: 500 }}>
            {isLiveKitProvider(providerKey)
              ? platformName
              : `${platformName} API`}
          </Typography>
          {hostedTargetId ? (
            <Typography
              sx={{
                typography: "s1",
                fontFamily: MONO,
                color: "text.secondary",
                wordBreak: "break-all",
              }}
            >
              {`· ${hostedTargetId}`}
            </Typography>
          ) : (
            <Typography sx={{ typography: "s2", color: "status.warning.fg" }}>
              · Target ID not set
            </Typography>
          )}
        </Stack>
      );
    }

    if (category === "github") {
      return (
        <Typography sx={{ typography: "s1" }}>
          Hosted sandbox · built fresh from the repository for every run
        </Typography>
      );
    }

    if (category === "upload") {
      return (
        <Typography sx={{ typography: "s1" }}>
          Hosted sandbox · built fresh from the uploaded folder for every run
        </Typography>
      );
    }

    if (category === "phone") {
      return (
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Typography sx={{ typography: "s1" }}>Phone call ·</Typography>
          <Typography sx={{ typography: "s1", fontFamily: MONO }}>
            {agent.contactNumber || "Not set"}
          </Typography>
        </Stack>
      );
    }

    // Endpoint or MCP
    if (editingEndpoint) {
      return (
        <Stack spacing={1} sx={{ width: "100%" }}>
          <Stack
            direction={{ xs: "column", sm: "row" }}
            spacing={1}
            alignItems={{ sm: "center" }}
          >
            <TextField
              size="small"
              fullWidth
              placeholder="https://agent.example.com/chat"
              value={endpointDraft}
              onChange={(e) => {
                setEndpointDraft(e.target.value);
                setEndpointError(null);
              }}
              error={Boolean(endpointError)}
              disabled={editConnection.isPending}
              inputProps={{
                "aria-label": "Endpoint URL",
                "data-testid": "connections-endpoint-input",
                style: { fontFamily: MONO },
              }}
            />
            <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={editConnection.isPending || !endpointDraft.trim()}
                onClick={saveEndpointEdit}
                data-testid="connections-endpoint-save"
              >
                Save
              </Button>
              <Button
                size="small"
                color="inherit"
                disabled={editConnection.isPending}
                onClick={() => {
                  setEditingEndpoint(false);
                  setEndpointKey("");
                  setEndpointError(null);
                }}
              >
                Cancel
              </Button>
            </Stack>
          </Stack>
          {/* Always shown: only the server decides whether the URL moved. */}
          <TextField
            size="small"
            fullWidth
            label="API key"
            type="password"
            autoComplete="new-password"
            value={endpointKey}
            onChange={(e) => {
              setEndpointKey(e.target.value);
              setEndpointError(null);
            }}
            disabled={editConnection.isPending}
            helperText="Leave blank to keep the saved key. A new host, port or scheme needs it entered again."
            inputProps={{ "data-testid": "connections-endpoint-key-input" }}
          />
          {endpointError && (
            <Typography sx={{ typography: "s3", color: "status.danger.fg" }}>
              {endpointError}
            </Typography>
          )}
        </Stack>
      );
    }

    const endpointLabel = agent.websocketUrl;
    return (
      <Typography
        sx={{
          typography: "s1",
          fontFamily: endpointLabel ? MONO : undefined,
          color: endpointLabel ? "text.primary" : "status.danger.fg",
          wordBreak: "break-all",
        }}
      >
        {category === "mcp"
          ? endpointLabel
            ? `MCP server · ${endpointLabel}`
            : "MCP server · endpoint URL not set"
          : endpointLabel || "Not set — simulations need an endpoint URL"}
      </Typography>
    );
  })();

  const editableEndpoint = category === "endpoint" || category === "mcp";

  return (
    <Stack spacing={3}>
      {managed && (
        <Alert severity="info" data-testid="connections-managed-banner">
          An environment manages this agent; change its connection and keys from{" "}
          {agent.managedBy?.name || "that environment"}.
        </Alert>
      )}

      {/* 1. How we reach it */}
      <Card title="How we reach it">
        <Box data-testid="connections-reach-card">
          <KvRow
            label="Reached at"
            testId="connections-reach-row"
            action={
              editableEndpoint && !editingEndpoint ? (
                <CustomTooltip
                  show={Boolean(editLockedReason)}
                  title={editLockedReason || ""}
                  size="small"
                  arrow
                >
                  <span>
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={!canEditConnection}
                      onClick={startEndpointEdit}
                      data-testid="connections-endpoint-edit"
                    >
                      {agent.websocketUrl ? "Edit" : "Add"}
                    </Button>
                  </span>
                </CustomTooltip>
              ) : null
            }
          >
            {reachContent}
          </KvRow>

          {/* Hosted LiveKit server URL */}
          {isHosted && isLiveKitProvider(providerKey) && (
            <KvRow label="LiveKit URL" testId="connections-livekit-url-row">
              <Typography
                sx={{
                  typography: "s1",
                  fontFamily: livekitUrl ? MONO : undefined,
                  color: livekitUrl ? "text.primary" : "text.secondary",
                  wordBreak: "break-all",
                }}
              >
                {livekitUrl || "Not set"}
              </Typography>
            </KvRow>
          )}

          {/* Hosted API key row (write-only masked + Replace key) */}
          {isHosted && (
            <KvRow
              label="API key"
              testId="connections-key-row"
              action={
                <CustomTooltip
                  show={Boolean(editLockedReason)}
                  title={editLockedReason || ""}
                  size="small"
                  arrow
                >
                  <span>
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={!canEditConnection}
                      onClick={() => setReplacingKey(true)}
                      data-testid="connections-replace-key-button"
                    >
                      {maskedKey ? "Replace key" : "Add key"}
                    </Button>
                  </span>
                </CustomTooltip>
              }
            >
              <Stack spacing={0.25}>
                <Typography
                  data-testid="connections-masked-key"
                  sx={{
                    typography: "s1",
                    fontFamily: maskedKey ? MONO : undefined,
                    color: maskedKey ? "text.primary" : "text.secondary",
                  }}
                >
                  {maskedKey || "Not saved"}
                </Typography>
                <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                  Write-only secret stored encrypted — never shown in full.
                </Typography>
              </Stack>
            </KvRow>
          )}

          {/* GitHub source facts */}
          {category === "github" &&
            (versionQuery.isLoading ||
              (!version && versionsList.isLoading)) && (
              <KvRow label="Repository">
                <LineSkeleton width={200} />
              </KvRow>
            )}
          {category === "github" && (
            <>
              {displayVersion?.source?.repository && (
                <KvRow label="Repository" testId="connections-repo-row">
                  <Typography
                    sx={{
                      typography: "s1",
                      fontFamily: MONO,
                      wordBreak: "break-all",
                    }}
                  >
                    {stripProtocol(displayVersion.source.repository)}
                    {displayVersion.source.subfolder
                      ? ` · ${displayVersion.source.subfolder}`
                      : ""}
                  </Typography>
                </KvRow>
              )}
              {displayVersion?.source?.ref && (
                <KvRow label="Branch" testId="connections-branch-row">
                  <Typography
                    sx={{
                      typography: "s1",
                      fontFamily: MONO,
                      wordBreak: "break-all",
                    }}
                  >
                    {displayVersion.source.ref}
                  </Typography>
                </KvRow>
              )}
              {displayVersion?.source?.commit_sha && (
                <KvRow label="Commit" testId="connections-commit-row">
                  <Typography
                    sx={{
                      typography: "s1",
                      fontFamily: MONO,
                      wordBreak: "break-all",
                    }}
                  >
                    {displayVersion.source.commit_sha}
                  </Typography>
                </KvRow>
              )}
            </>
          )}

          {/* Code upload facts */}
          {category === "upload" && (
            <KvRow label="Source" testId="connections-upload-source-row">
              <Typography sx={{ typography: "s1" }}>
                Code upload
                {displayVersion?.source?.archive_artifact_id ? (
                  <Box
                    component="span"
                    sx={{
                      fontFamily: MONO,
                      color: "text.secondary",
                      ml: 0.75,
                    }}
                  >
                    {`· ${displayVersion.source.archive_artifact_id.slice(0, 12)}`}
                  </Box>
                ) : null}
              </Typography>
            </KvRow>
          )}

          {/* Code / upload environment values link */}
          {isCode && (
            <KvRow
              label="Keys & values"
              testId="connections-values-link-row"
              action={
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  onClick={() =>
                    navigate(
                      `${agentDetailPath(agentId, "definition")}${search}`,
                    )
                  }
                >
                  Manage values
                </Button>
              }
            >
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                Stored encrypted by name under Environment values on the
                Definition tab — never shown in full.
              </Typography>
            </KvRow>
          )}

          {/* Hosted voice phone number & call direction */}
          {isHosted && agent.contactNumber && (
            <KvRow label="Phone number">
              <Typography sx={{ typography: "s1", fontFamily: MONO }}>
                {agent.contactNumber}
              </Typography>
            </KvRow>
          )}

          {(isHosted || category === "phone") &&
            callSummaryParts.length > 0 && (
              <KvRow label="Calls">
                <Typography sx={{ typography: "s1" }}>
                  {callSummaryParts.join(" · ")}
                </Typography>
              </KvRow>
            )}

          <KvRow label="Connected">
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              {formatConnectedDate(agent.createdAt)}
            </Typography>
          </KvRow>

          {category === "github" &&
            agent.sourceCheckIntervalSeconds != null &&
            agent.sourceCheckIntervalSeconds > 0 && (
              <KvRow label="Last checked" testId="connections-last-checked-row">
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  {syncedText(lastCheckedAt)}
                </Typography>
              </KvRow>
            )}

          {/* Move… footer row (hosted platform agents only) */}
          {isHosted && (
            <Stack
              direction={{ xs: "column", sm: "row" }}
              alignItems={{ xs: "flex-start", sm: "center" }}
              spacing={1.5}
              data-testid="connections-move-row"
              sx={{
                px: 2,
                py: 1.25,
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography
                sx={{
                  typography: "s2",
                  color: "text.subtitle",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {`Moved off ${platformName}, or rebuilt under a new ID? It stays this agent.`}
              </Typography>
              <CustomTooltip
                show={Boolean(editLockedReason)}
                title={editLockedReason || ""}
                size="small"
                arrow
              >
                <span>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    disabled={!canEditConnection}
                    onClick={() => setMoving(true)}
                    data-testid="connections-move-button"
                  >
                    Move…
                  </Button>
                </span>
              </CustomTooltip>
            </Stack>
          )}
        </Box>
      </Card>

      {/* 2. Source and sync */}
      <Card
        title={category === "upload" ? "Upload" : "Source and sync"}
        action={
          <Stack direction="row" alignItems="center" spacing={1}>
            <Button
              size="small"
              color="inherit"
              onClick={() =>
                navigate(`${agentDetailPath(agentId, "versions")}${search}`)
              }
            >
              View versions
            </Button>
            <CustomTooltip
              show={!canUpdate}
              title="You don't have permission to add versions."
              size="small"
              arrow
            >
              <span>
                <Button
                  size="small"
                  variant="outlined"
                  color="inherit"
                  disabled={!canUpdate || change.isPending}
                  startIcon={<Iconify icon={nextAction.icon} width={14} />}
                  onClick={() =>
                    nextAction.kind === "sync"
                      ? handleSync()
                      : setAddingVersion(true)
                  }
                  data-testid="connections-sync-action"
                >
                  {nextAction.kind === "sync" ? "Sync now" : nextAction.label}
                </Button>
              </span>
            </CustomTooltip>
          </Stack>
        }
      >
        <Box data-testid="connections-sync-card">
          <KvRow label="Current version">
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography
                data-testid="connections-current-version"
                sx={{ typography: "s1", fontFamily: MONO, fontWeight: 500 }}
              >
                {agent.activeVersionNumber != null
                  ? `v${agent.activeVersionNumber}`
                  : newestVersion?.check === "pending"
                    ? `Reading ${newestVersion.label}…`
                    : "No active version"}
              </Typography>
              {agent.versionCount != null && agent.versionCount > 0 && (
                <Pill>{`${agent.versionCount} total`}</Pill>
              )}
            </Stack>
          </KvRow>
          <KvRow label="Updates">
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {syncCopy}
            </Typography>
          </KvRow>
        </Box>
      </Card>

      {/* 3. Tracing project (F1–F4) */}
      <Stack spacing={1.5}>
        <Card title="Tracing project">
          <Box data-testid="connections-tracing-card">
            <KvRow
              label="Project"
              testId="connections-tracing-row"
              action={
                observe ? (
                  <>
                    {!tracingPending && (
                      <Link
                        href={observeProjectPath(observe.id)}
                        target="_blank"
                        rel="noopener noreferrer"
                        underline="hover"
                        sx={{ typography: "s2", fontWeight: 500 }}
                      >
                        Open in Observe
                      </Link>
                    )}
                    {!tracingPending && (
                      <Link
                        component={RouterLink}
                        to={paths.dashboard.errorFeed.root}
                        underline="hover"
                        sx={{ typography: "s2", fontWeight: 500 }}
                      >
                        View issues
                      </Link>
                    )}
                    {tracingPending && !isPollingHosted && (
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        onClick={() => setTracingPanelMode("setup")}
                      >
                        Set up tracing
                      </Button>
                    )}
                    <CustomTooltip
                      show={!canUpdate || managed}
                      title={
                        managed
                          ? "An environment manages this agent; change it from there."
                          : "You don't have permission to change the tracing project."
                      }
                      size="small"
                      arrow
                    >
                      <span>
                        <Button
                          size="small"
                          variant="outlined"
                          color="inherit"
                          disabled={!canUpdate || managed}
                          onClick={() =>
                            setTracingPanelMode((prev) =>
                              prev === "link" ? null : "link",
                            )
                          }
                          data-testid="connections-tracing-change"
                        >
                          Change
                        </Button>
                      </span>
                    </CustomTooltip>
                  </>
                ) : (
                  <CustomTooltip
                    show={!canUpdate || managed}
                    title={
                      managed
                        ? "An environment manages this agent; change it from there."
                        : "You don't have permission to link a tracing project."
                    }
                    size="small"
                    arrow
                  >
                    <span>
                      <Button
                        size="small"
                        variant="outlined"
                        color="inherit"
                        disabled={!canUpdate || managed}
                        onClick={() =>
                          setTracingPanelMode((prev) =>
                            prev === "link" ? null : "link",
                          )
                        }
                        data-testid="connections-tracing-link"
                      >
                        Link a project
                      </Button>
                    </span>
                  </CustomTooltip>
                )
              }
            >
              {observe ? (
                <Typography sx={{ typography: "s1" }}>
                  <Box component="span" sx={{ fontWeight: 600 }}>
                    {observe.name}
                  </Box>
                  {tracingStatusText && (
                    <Box component="span" sx={{ color: "text.subtitle" }}>
                      {` · ${tracingStatusText}`}
                    </Box>
                  )}
                </Typography>
              ) : (
                <Typography sx={{ typography: "s2", color: "text.subtitle" }}>
                  Not linked
                </Typography>
              )}
            </KvRow>

            {!observe && !isPollingHosted && (
              <Stack
                direction={{ xs: "column", sm: "row" }}
                alignItems={{ xs: "flex-start", sm: "center" }}
                spacing={1.5}
                sx={{
                  px: 2,
                  py: 1.25,
                  borderTop: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Typography
                  sx={{ typography: "s3", color: "text.subtitle", flex: 1 }}
                >
                  No project traces it yet? Add traceAI to the agent&apos;s
                  code, then link the project it sends to.
                </Typography>
                <Stack direction="row" spacing={1.5} alignItems="center">
                  <Button
                    size="small"
                    color="inherit"
                    onClick={() => setTracingPanelMode("setup")}
                  >
                    Set up tracing
                  </Button>
                  <Link
                    href={TRACEAI_DOCS_URL}
                    target="_blank"
                    rel="noopener noreferrer"
                    underline="hover"
                    sx={{ typography: "s3", fontWeight: 600 }}
                  >
                    traceAI setup
                  </Link>
                </Stack>
              </Stack>
            )}

            <Box
              sx={{
                px: 2,
                py: 1,
                borderTop: "1px solid",
                borderColor: "divider",
              }}
            >
              <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                {simulationTracesCopy({
                  agentKind: agent.agentKind,
                  source: agent.source,
                  provider: agent.provider,
                  projectName: observe?.name,
                })}
              </Typography>
            </Box>

            {tracingPanelMode && (
              <LinkTracingProjectPanel
                agent={agent}
                mode={tracingPanelMode}
                canEdit={canUpdate && !managed}
                onModeChange={(nextMode) => setTracingPanelMode(nextMode)}
                onClose={() => setTracingPanelMode(null)}
              />
            )}
          </Box>
        </Card>

        {isPollingHosted && (
          <ObservabilityToggle agent={agent} isCode={false} />
        )}
      </Stack>

      {/* 4. Danger / Delete section (E7, AC 16) */}
      <Card title="Delete agent">
        <Stack
          direction={{ xs: "column", sm: "row" }}
          alignItems={{ xs: "flex-start", sm: "center" }}
          spacing={2}
          data-testid="connections-delete-card"
          sx={{ px: 2, py: 1.5 }}
        >
          <Stack spacing={0.75} sx={{ flex: 1, minWidth: 0 }}>
            {testedByEnvs ? (
              <>
                <Typography
                  data-testid="delete-blocked-reason"
                  sx={{ typography: "s2", color: "text.secondary" }}
                >
                  {deleteBlocked}
                </Typography>
                {environments.length > 0 && (
                  <Stack
                    direction="row"
                    flexWrap="wrap"
                    useFlexGap
                    spacing={1}
                    data-testid="delete-blocker-links"
                  >
                    {environments.map((env) => (
                      <Link
                        key={env.id}
                        component={RouterLink}
                        to={paths.dashboard.simulate.environments.detail(
                          env.id,
                        )}
                        underline="always"
                        sx={{ typography: "s2", fontWeight: 500 }}
                      >
                        {env.name}
                      </Link>
                    ))}
                  </Stack>
                )}
              </>
            ) : (
              <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                {`Removes ${agent.name} and its versions from Connected agents. Runs that already happened keep their results.`}
              </Typography>
            )}
          </Stack>
          <CustomTooltip
            show={!canDelete && !deleteBlocked}
            title="You don't have permission to delete this agent."
            size="small"
            arrow
          >
            <span>
              <Button
                size="small"
                variant="outlined"
                color="error"
                disabled={
                  Boolean(deleteBlocked) || !canDelete || deleteAgent.isPending
                }
                startIcon={
                  <Iconify
                    icon="solar:trash-bin-minimalistic-linear"
                    width={14}
                  />
                }
                onClick={() => setConfirmDelete(true)}
                data-testid="connections-delete-button"
              >
                Delete agent
              </Button>
            </span>
          </CustomTooltip>
        </Stack>
      </Card>

      {/* Dialogs */}
      {replacingKey && isHosted && (
        <VoiceCredentialsDialog
          agent={agent}
          mode="replace-key"
          hasStoredKey={Boolean(maskedKey)}
          onClose={() => setReplacingKey(false)}
        />
      )}

      {moving && isHosted && (
        <MoveAgentDialog
          open
          agent={agent}
          version={displayVersion}
          onClose={() => setMoving(false)}
        />
      )}

      {addingVersion && nextAction.kind === "upload" && (
        <UploadVersionDialog
          agent={agent}
          open
          onClose={() => setAddingVersion(false)}
        />
      )}

      {addingVersion && nextAction.kind === "edit" && (
        <SyncAgentDialog
          agent={agent}
          onClose={() => setAddingVersion(false)}
        />
      )}

      {addingVersion && nextAction.kind === "manual" && (
        <AddVersionDialog
          agent={agent}
          open
          onClose={() => setAddingVersion(false)}
        />
      )}

      <ConfirmDialog
        open={confirmDelete}
        onClose={() => setConfirmDelete(false)}
        title={`Delete ${agent.name}?`}
        content={`${agent.name} and its versions are removed from Connected agents. Runs that already happened keep their results.`}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={deleteAgent.isPending}
            onClick={handleDelete}
          >
            Delete
          </Button>
        }
      />
    </Stack>
  );
}
