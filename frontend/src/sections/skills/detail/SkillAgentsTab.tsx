import { useMemo, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { agentDetailQueryKey } from "src/api/agents/agentDetail";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { useAuthContext } from "src/auth/hooks";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import StatusBadge from "src/components/status-badge";
import { agentDetailPath } from "src/sections/agent-playground/connected/detail/agentDetailTabs";
import { isLibrarySkillsSupported } from "src/sections/agent-playground/connected/detail/agentSkillsUtils";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

export interface SkillAttachedAgentRow {
  agentId: string;
  agentName: string;
  agentVersionId: string;
  agentVersionNumber: number;
  source: string | null;
  observeProject?: { id: string; name: string } | null;
  selector: { label?: string; version_id?: string };
  selectorKind: "label" | "version";
  label: string | null;
  resolvedVersionId: string | null;
  resolvedVersionNumber: number | null;
  display: string;
  attachedAt: string | null;
}

interface WorkspaceAgentOption {
  id: string;
  name: string;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
}

export interface SkillAgentsTabProps {
  skill: {
    id: string;
    name: string;
    latestVersion: number | null;
    latest?: { id: string; number: number } | null;
    labels?: Array<{ name: string; version: number; versionId?: string }>;
    agents?: SkillAttachedAgentRow[];
  };
}

export default function SkillAgentsTab({ skill }: SkillAgentsTabProps) {
  const queryClient = useQueryClient();
  const { role = "" } = useAuthContext() as { role?: string };
  const canEditAgents = Boolean(
    RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role],
  );

  const attachedAgents = useMemo(() => skill.agents ?? [], [skill.agents]);
  const attachedAgentIds = useMemo(
    () => new Set(attachedAgents.map((row) => row.agentId)),
    [attachedAgents],
  );

  const agentsQuery = useConnectedAgents(
    { page: 0, pageSize: 100, search: "", filters: {} },
    { refetchOnWindowFocus: undefined, enabled: canEditAgents },
  );
  const workspaceAgents = useMemo(
    () => (agentsQuery.data?.items || []) as WorkspaceAgentOption[],
    [agentsQuery.data],
  );

  const defaultSelector = useMemo(() => {
    const labels = skill.labels || [];
    if (labels.some((item) => item.name === "production")) {
      return { label: "production" };
    }
    if (labels.length > 0) {
      return { label: labels[0].name };
    }
    if (skill.latest?.id) {
      return { version_id: skill.latest.id };
    }
    return { label: "production" };
  }, [skill.labels, skill.latest]);

  const [selectedAgentId, setSelectedAgentId] = useState("");
  const [selectorValue, setSelectorValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [errorText, setErrorText] = useState("");
  const [detachRow, setDetachRow] = useState<SkillAttachedAgentRow | null>(
    null,
  );

  const selectorOptions = useMemo(() => {
    const items: Array<{
      key: string;
      label: string;
      selector: { label?: string; version_id?: string };
    }> = [];
    for (const lbl of skill.labels || []) {
      items.push({
        key: `label:${lbl.name}`,
        label: `Follows ${lbl.name} · v${lbl.version}`,
        selector: { label: lbl.name },
      });
    }
    if (skill.latest?.id) {
      items.push({
        key: `version:${skill.latest.id}`,
        label: `Pinned · v${skill.latest.number}`,
        selector: { version_id: skill.latest.id },
      });
    }
    return items;
  }, [skill.labels, skill.latest]);

  const activeSelectorKey = selectorValue || selectorOptions[0]?.key || "";
  const activeSelector =
    selectorOptions.find((item) => item.key === activeSelectorKey)?.selector ??
    defaultSelector;

  const invalidateAll = async (agentId: string) => {
    await Promise.all([
      queryClient.invalidateQueries({ queryKey: ["skills"] }),
      queryClient.invalidateQueries({ queryKey: agentDetailQueryKey(agentId) }),
      queryClient.invalidateQueries({
        queryKey: ["agent-definition-versions", agentId],
      }),
      queryClient.invalidateQueries({
        queryKey: ["agents", "version", agentId],
      }),
    ]);
  };

  const handleAttach = async () => {
    if (!selectedAgentId || busy) return;
    setBusy(true);
    setErrorText("");
    try {
      const response = (
        await axios.post(
          endpoints.agentDefinitions.changeVersion(selectedAgentId),
          {
            kind: "skills",
            attach: [{ skill_id: skill.id, selector: activeSelector }],
          },
        )
      ).data;
      await invalidateAll(selectedAgentId);
      const targetName =
        workspaceAgents.find((item) => item.id === selectedAgentId)?.name ||
        "agent";
      const versionNumber = response?.version?.version_number;
      enqueueSnackbar(
        versionNumber != null
          ? `Attached to ${targetName} as v${versionNumber}.`
          : `Attached to ${targetName}.`,
        { variant: "success" },
      );
      setSelectedAgentId("");
    } catch (err) {
      setErrorText(
        errorMessage(err) || "Could not attach this skill to the agent.",
      );
    } finally {
      setBusy(false);
    }
  };

  const handleConfirmDetach = async () => {
    if (!detachRow || busy) return;
    setBusy(true);
    setErrorText("");
    try {
      const response = (
        await axios.post(
          endpoints.agentDefinitions.changeVersion(detachRow.agentId),
          {
            kind: "skills",
            detach: [skill.id],
          },
        )
      ).data;
      await invalidateAll(detachRow.agentId);
      const versionNumber = response?.version?.version_number;
      enqueueSnackbar(
        versionNumber != null
          ? `Detached from ${detachRow.agentName} (v${versionNumber}).`
          : `Detached from ${detachRow.agentName}.`,
        { variant: "success" },
      );
      setDetachRow(null);
    } catch (err) {
      setErrorText(
        errorMessage(err) || "Could not detach this skill from the agent.",
      );
    } finally {
      setBusy(false);
    }
  };

  const canAttach = Boolean(skill.latestVersion && canEditAgents);

  return (
    <Stack spacing={3} sx={{ minWidth: 0 }}>
      {errorText && <Alert severity="error">{errorText}</Alert>}

      <Stack spacing={1.5}>
        <Typography component="h2" sx={{ typography: "m3", fontWeight: 500 }}>
          Attached agents ({attachedAgents.length})
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          Live workspace agents whose current version attaches this skill.
          Detaching creates a new agent version while preserving version
          history.
        </Typography>

        {attachedAgents.length === 0 ? (
          <EmptyState
            title="No agents attached yet"
            description="Attach this skill to a code or upload agent below, or from the agent's Skills tab."
          />
        ) : (
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.paper",
              overflow: "hidden",
            }}
          >
            <Stack
              divider={
                <Box sx={{ borderTop: "1px solid", borderColor: "divider" }} />
              }
            >
              {attachedAgents.map((row) => (
                <Stack
                  key={`${row.agentId}:${row.agentVersionId}`}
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
                        to={agentDetailPath(row.agentId, "skills")}
                        underline="hover"
                        color="text.primary"
                        sx={{ typography: "s1", fontWeight: 500 }}
                      >
                        {row.agentName}
                      </Link>
                      <StatusBadge status="released" label={row.display} />
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        v{row.agentVersionNumber}
                      </Typography>
                    </Stack>
                    <Typography
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {row.observeProject
                        ? `Tracing project: ${row.observeProject.name}`
                        : "Tracing project: Unknown"}
                    </Typography>
                  </Stack>

                  {canEditAgents && (
                    <Button
                      size="small"
                      variant="outlined"
                      color="inherit"
                      disabled={busy}
                      onClick={() => setDetachRow(row)}
                      sx={{ flexShrink: 0 }}
                    >
                      Detach
                    </Button>
                  )}
                </Stack>
              ))}
            </Stack>
          </Box>
        )}
      </Stack>

      {canAttach && (
        <Stack
          spacing={1.5}
          sx={{
            p: 2,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.paper",
          }}
        >
          <Typography component="h3" sx={{ typography: "m3", fontWeight: 500 }}>
            Attach to an agent
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Code and upload agents can attach library skills. Hosted, endpoint,
            phone, and MCP agents are marked unsupported.
          </Typography>

          {agentsQuery.isPending ? (
            <ContentSkeleton
              variant="rows"
              rows={2}
              label="Loading workspace agents"
            />
          ) : (
            <Stack
              direction={{ xs: "column", sm: "row" }}
              spacing={1.5}
              alignItems={{ xs: "stretch", sm: "flex-start" }}
            >
              <TextField
                select
                size="small"
                label="Agent"
                value={selectedAgentId}
                disabled={busy}
                onChange={(event) => {
                  setSelectedAgentId(event.target.value);
                  setErrorText("");
                }}
                sx={{ flex: 1, minWidth: 220 }}
              >
                {workspaceAgents.length === 0 && (
                  <MenuItem value="" disabled>
                    No agents in this workspace
                  </MenuItem>
                )}
                {workspaceAgents.map((agentItem) => {
                  const supported = isLibrarySkillsSupported(agentItem);
                  const already = attachedAgentIds.has(agentItem.id);
                  return (
                    <MenuItem
                      key={agentItem.id}
                      value={agentItem.id}
                      disabled={!supported}
                    >
                      {agentItem.name}
                      {!supported
                        ? " · Unsupported"
                        : already
                          ? " · Attached"
                          : ""}
                    </MenuItem>
                  );
                })}
              </TextField>

              {selectorOptions.length > 0 && (
                <TextField
                  select
                  size="small"
                  label="Update rule"
                  value={activeSelectorKey}
                  disabled={busy}
                  onChange={(event) => setSelectorValue(event.target.value)}
                  sx={{ minWidth: 220 }}
                >
                  {selectorOptions.map((option) => (
                    <MenuItem key={option.key} value={option.key}>
                      {option.label}
                    </MenuItem>
                  ))}
                </TextField>
              )}

              <Button
                variant="contained"
                size="small"
                disabled={!selectedAgentId || busy}
                onClick={handleAttach}
                sx={{
                  flexShrink: 0,
                  alignSelf: { xs: "flex-start", sm: "center" },
                }}
              >
                {busy ? "Attaching…" : "Attach"}
              </Button>
            </Stack>
          )}
        </Stack>
      )}

      <ConfirmDialog
        open={Boolean(detachRow)}
        onClose={() => {
          if (!busy) setDetachRow(null);
        }}
        title={
          detachRow
            ? `Detach from ${detachRow.agentName}?`
            : "Detach from agent?"
        }
        content="Detaching saves a new agent version on the same commit. Earlier agent versions keep their history."
        action={
          <Button
            variant="contained"
            color="error"
            disabled={busy}
            onClick={handleConfirmDetach}
          >
            {busy ? "Detaching…" : "Detach"}
          </Button>
        }
      />
    </Stack>
  );
}
