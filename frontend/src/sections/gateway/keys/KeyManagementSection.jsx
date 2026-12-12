import React, { useState, useMemo } from "react";
import {
  Box,
  Typography,
  Button,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Skeleton,
  InputAdornment,
  Chip,
} from "@mui/material";
import {
  useGuardrailPolicies,
  policiesForKey,
} from "../guardrails/hooks/useGuardrailPolicies";
import {
  DORMANT_POLICY_LABEL,
  isDormantPolicy,
} from "../guardrails/policyStatus";
import Section from "src/components/section";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import ListToolbar from "src/components/list-toolbar";
import SectionHeader from "../components/SectionHeader";
import PageErrorState from "../components/PageErrorState";
import { GATEWAY_ICONS } from "../constants/gatewayIcons";
import { useApiKeys, useSyncApiKeys } from "./hooks/useApiKeys";
import { useGatewayContext } from "../context/useGatewayContext";
import CreateKeyDialog from "./CreateKeyDialog";
import KeyDetailDrawer from "./KeyDetailDrawer";
import { formatDate } from "../utils/formatters";
import EmptyState from "src/components/empty-state";
import { useAuthContext } from "src/auth/hooks";
import { useWorkspace } from "src/contexts/WorkspaceContext";

const STATUS_FILTERS = [
  { value: "", label: "All" },
  { value: "active", label: "Active" },
  { value: "revoked", label: "Revoked" },
  { value: "expired", label: "Expired" },
];

const KeyManagementSection = () => {
  const [statusFilter, setStatusFilter] = useState("");
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedKeyId, setSelectedKeyId] = useState(null);
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const { gatewayId } = useGatewayContext();
  const { user, orgLevel, wsLevel } = useAuthContext();
  const { currentWorkspaceRole } = useWorkspace();

  const orgRole = String(
    user?.organization_role ?? user?.organizationRole ?? user?.role ?? "",
  ).toLowerCase();
  const wsRole = String(currentWorkspaceRole || "").toLowerCase();
  const isOrgAdmin =
    orgRole === "owner" ||
    orgRole === "admin" ||
    (typeof orgLevel === "number" && orgLevel >= 8);
  const isViewer =
    !isOrgAdmin &&
    (wsRole === "workspace_viewer" ||
      wsRole === "workspace viewer" ||
      wsRole === "viewer" ||
      wsLevel === 1 ||
      (!wsRole &&
        typeof wsLevel !== "number" &&
        (orgRole === "viewer" || orgRole === "member_view_only")));

  const { data: keys, isLoading, error, refetch } = useApiKeys(gatewayId);
  const syncMutation = useSyncApiKeys();
  const { data: policies = [] } = useGuardrailPolicies();

  // Client-side filters
  const filteredKeys = useMemo(() => {
    if (!keys) return [];
    let result = keys;
    if (statusFilter) {
      result = result.filter((k) => k.status === statusFilter);
    }
    if (searchQuery.trim()) {
      const q = searchQuery.toLowerCase();
      result = result.filter(
        (k) =>
          k.name?.toLowerCase().includes(q) ||
          k.owner?.toLowerCase().includes(q) ||
          k.keyPrefix?.toLowerCase().includes(q),
      );
    }
    return result;
  }, [keys, statusFilter, searchQuery]);

  const handleSync = () => {
    if (!gatewayId) return;
    syncMutation.mutate(gatewayId, {
      onSuccess: (result) => {
        enqueueSnackbar(`Synced ${result?.synced ?? 0} keys from gateway`, {
          variant: "success",
        });
      },
      onError: () => {
        enqueueSnackbar("Failed to sync keys from gateway", {
          variant: "error",
        });
      },
    });
  };

  if (isLoading) {
    return (
      <Box p={3}>
        <Stack direction="row" justifyContent="space-between" mb={3}>
          <Skeleton width={200} height={40} />
          <Skeleton width={120} height={36} variant="rounded" />
        </Stack>
        <Skeleton width="100%" height={48} variant="rounded" sx={{ mb: 1 }} />
        <Section variant="panel">
          {[...Array(5)].map((_, i) => (
            <Stack
              key={i}
              direction="row"
              spacing={2}
              sx={{
                px: 2,
                py: 1.5,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              <Skeleton width="25%" height={20} />
              <Skeleton width="15%" height={20} />
              <Skeleton width="15%" height={20} />
              <Skeleton width="20%" height={20} />
              <Skeleton width="15%" height={20} />
            </Stack>
          ))}
        </Section>
      </Box>
    );
  }

  if (error) {
    return (
      <Box p={3}>
        <PageErrorState
          message={`Failed to load API keys: ${error.message}`}
          onRetry={refetch}
        />
      </Box>
    );
  }

  return (
    <Box p={3}>
      {/* Header */}
      <SectionHeader
        sx={{ mb: 1.5 }}
        icon={GATEWAY_ICONS.keys}
        title="API Keys"
        subtitle="Create and manage API keys for gateway access"
        actions={
          isViewer
            ? []
            : [
                {
                  label: syncMutation.isPending ? "Syncing..." : "Sync",
                  variant: "outlined",
                  size: "small",
                  icon: "solar:refresh-linear",
                  onClick: handleSync,
                  disabled: syncMutation.isPending,
                },
                ...(keys?.length === 0
                  ? []
                  : [
                      {
                        label: "Create Key",
                        variant: "contained",
                        size: "small",
                        icon: "solar:add-linear",
                        onClick: () => setCreateDialogOpen(true),
                      },
                    ]),
              ]
        }
      />

      {/* Filters */}
      {keys?.length !== 0 && (
        <ListToolbar>
          <TextField
            placeholder="Search by name or owner..."
            size="small"
            value={searchQuery}
            onChange={(e) => setSearchQuery(e.target.value)}
            sx={{ width: 280 }}
            InputProps={{
              startAdornment: (
                <InputAdornment position="start">
                  <Iconify icon="solar:magnifier-linear" width={16} />
                </InputAdornment>
              ),
            }}
          />
          <ToggleButtonGroup
            value={statusFilter}
            exclusive
            onChange={(_, val) => val !== null && setStatusFilter(val)}
            size="small"
          >
            {STATUS_FILTERS.map((f) => (
              <ToggleButton key={f.value} value={f.value}>
                {f.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        </ListToolbar>
      )}

      {/* Table */}
      {filteredKeys.length === 0 ? (
        <EmptyState
          variant={keys?.length === 0 ? "first-run" : "no-results"}
          icon="solar:key-linear"
          title={
            keys?.length === 0
              ? "No API keys yet"
              : "No keys match your filters"
          }
          description={
            keys?.length === 0
              ? isViewer
                ? "Viewers have read-only access and cannot create gateway keys."
                : "Create a key to send requests through the gateway from your code."
              : undefined
          }
          action={
            keys?.length === 0 && !isViewer ? (
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={() => setCreateDialogOpen(true)}
              >
                Create key
              </Button>
            ) : undefined
          }
          sx={{ pt: 6, pb: 6 }}
        />
      ) : (
        <>
          <TableContainer>
            <Table size="small">
              <TableHead>
                <TableRow>
                  <TableCell>Name</TableCell>
                  <TableCell>Key</TableCell>
                  <TableCell>Status</TableCell>
                  <TableCell>Owner</TableCell>
                  <TableCell>Models</TableCell>
                  <TableCell>Guardrail policies</TableCell>
                  <TableCell>Created</TableCell>
                  <TableCell>Last Used</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {filteredKeys.map((key) => (
                  <TableRow
                    key={key.id}
                    hover
                    sx={{ cursor: "pointer" }}
                    onClick={() => setSelectedKeyId(key.id)}
                  >
                    <TableCell>
                      <Typography variant="body2" fontWeight={500}>
                        {key.name}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography
                        variant="body2"
                        sx={{
                          fontFamily: "monospace",
                          color: "text.secondary",
                        }}
                      >
                        {key.keyPrefix ? `${key.keyPrefix}****` : "\u2014"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <StatusBadge status={key.status} />
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {key.owner || "\u2014"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography
                        variant="body2"
                        color="text.secondary"
                        noWrap
                        sx={{ maxWidth: 200 }}
                      >
                        {key.allowedModels?.length > 0
                          ? key.allowedModels.join(", ")
                          : "All"}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Stack direction="row" gap={0.5} alignItems="center">
                        {policiesForKey(policies, key.id)
                          .slice(0, 2)
                          .map((policy) => (
                            <Chip
                              key={policy.id}
                              label={
                                isDormantPolicy(policy)
                                  ? `${policy.name} · not running`
                                  : policy.name
                              }
                              title={
                                isDormantPolicy(policy)
                                  ? DORMANT_POLICY_LABEL
                                  : undefined
                              }
                              data-testid={
                                isDormantPolicy(policy)
                                  ? `key-policy-chip-dormant-${policy.id}`
                                  : undefined
                              }
                              size="small"
                              variant="outlined"
                            />
                          ))}
                        {policiesForKey(policies, key.id).length > 2 && (
                          <Typography variant="s3" color="text.secondary">
                            +{policiesForKey(policies, key.id).length - 2}
                          </Typography>
                        )}
                      </Stack>
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {formatDate(key.created_at)}
                      </Typography>
                    </TableCell>
                    <TableCell>
                      <Typography variant="body2" color="text.secondary">
                        {formatDate(key.last_used_at)}
                      </Typography>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>

          <Typography variant="body2" color="text.secondary" mt={2}>
            Showing {filteredKeys.length} key
            {filteredKeys.length !== 1 ? "s" : ""}
          </Typography>
        </>
      )}

      {/* Create dialog */}
      <CreateKeyDialog
        open={createDialogOpen}
        onClose={() => setCreateDialogOpen(false)}
        gatewayId={gatewayId}
      />

      {/* Detail drawer */}
      <KeyDetailDrawer
        keyId={selectedKeyId}
        open={Boolean(selectedKeyId)}
        onClose={() => setSelectedKeyId(null)}
        gatewayId={gatewayId}
        policies={policies}
      />
    </Box>
  );
};

export default KeyManagementSection;
