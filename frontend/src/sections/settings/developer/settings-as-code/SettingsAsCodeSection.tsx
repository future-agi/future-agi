import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Box,
  Button,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import { useWorkspacesList } from "src/api/workspaces/list";
import { useAuthContext } from "src/auth/hooks";
import CodeBlock from "src/components/code-block";
import ContentSkeleton from "src/components/content-skeleton";
import { ConfirmDialog } from "src/components/custom-dialog";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import type { ConfigPlan, ManagedSettingItem } from "./api";
import { formatWorkspaceConfigError } from "./errorMessages";
import {
  buildSettingsCommands,
  formatProfileSlug,
  SETTINGS_FILE_NAME,
  SETTINGS_YAML_SAMPLE,
} from "./examples";
import {
  useAppliedConfigPlans,
  useCreateRollbackPlan,
  usePendingConfigPlans,
  useWorkspaceConfigState,
} from "./hooks";
import PlanDrawer from "./PlanDrawer";
import PromoteDrawer, { type WorkspaceOption } from "./PromoteDrawer";

const KIND_LABEL: Record<string, string> = {
  prompts: "Prompt",
};

function formatRelativeTime(iso?: string | null): string {
  if (!iso) return "—";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "—";
  const diffSeconds = Math.max(
    0,
    Math.floor((Date.now() - date.getTime()) / 1000),
  );
  if (diffSeconds < 60) return "Just now";
  const mins = Math.floor(diffSeconds / 60);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return days === 1 ? "1 day ago" : `${days} days ago`;
}

function formatPlanWhat(plan: ConfigPlan): { heading: string; detail: string } {
  const wsName = plan.workspace.name;
  const total = plan.changes.length;
  const appliedCount = plan.results.filter(
    (r) => r.status === "applied",
  ).length;
  const countText =
    plan.status === "partially_applied"
      ? `${appliedCount} of ${total} applied`
      : total === 1
        ? "1 change"
        : `${total} changes`;

  if (plan.origin === "promote") {
    const fromName = plan.source_workspace?.name ?? "another workspace";
    return {
      heading: `Promote · ${wsName}`,
      detail: plan.source_plan_ref
        ? `${countText} from ${fromName} @ ${plan.source_plan_ref}`
        : `${countText} from ${fromName}`,
    };
  }
  if (plan.origin === "rollback") {
    return {
      heading: `Rollback · ${wsName}`,
      detail: plan.source_plan_ref
        ? `Undid ${plan.source_plan_ref} · ${countText}`
        : countText,
    };
  }
  return {
    heading: `Apply · ${wsName}`,
    detail: plan.source_label
      ? `from ${plan.source_label} · ${countText}`
      : countText,
  };
}

function formatPlanSummaryLine(plan: ConfigPlan): string {
  const { add, change, remove, adopt } = plan.summary;
  const parts: string[] = [];
  if (add > 0) parts.push(`+${add}`);
  if (change + adopt > 0) parts.push(`~${change + adopt}`);
  if (remove > 0) parts.push(`−${remove}`);
  return parts.length > 0 ? parts.join("  ") : "No changes";
}

function renderManagedState(item: ManagedSettingItem) {
  if (item.state === "drift") {
    return (
      <Tooltip
        title="Changed in the console since the last apply"
        placement="top"
      >
        <Typography
          component="span"
          sx={{ typography: "s1", color: "status.warning.fg", fontWeight: 500 }}
        >
          Drift
        </Typography>
      </Tooltip>
    );
  }
  if (item.state === "missing") {
    return (
      <Tooltip
        title="Deleted in the console since the last apply"
        placement="top"
      >
        <Typography
          component="span"
          sx={{ typography: "s1", color: "status.danger.fg", fontWeight: 500 }}
        >
          Missing
        </Typography>
      </Tooltip>
    );
  }
  return (
    <Tooltip title={`Matches ${SETTINGS_FILE_NAME}`} placement="top">
      <Typography
        component="span"
        sx={{ typography: "s1", color: "text.secondary" }}
      >
        In sync
      </Typography>
    </Tooltip>
  );
}

export default function SettingsAsCodeSection() {
  const [searchParams, setSearchParams] = useSearchParams();
  const { user } = useAuthContext();
  const {
    currentWorkspaceId,
    currentWorkspaceName,
    currentWorkspaceDisplayName,
    currentWorkspaceRole,
    wsLevel,
  } = useWorkspace();

  const { data: rawWorkspaces } = useWorkspacesList({
    enabled: Boolean(currentWorkspaceId),
  });

  const workspaceName =
    currentWorkspaceName || currentWorkspaceDisplayName || "staging";

  const workspaces: WorkspaceOption[] = useMemo(
    () =>
      Array.isArray(rawWorkspaces)
        ? rawWorkspaces.map((w: WorkspaceOption) => ({
            id: w.id,
            name: w.name,
            display_name: w.display_name,
          }))
        : [],
    [rawWorkspaces],
  );

  // Admin check mirrors backend CanApplyWorkspaceSettings (Org Admin/Owner or Workspace Admin).
  const authUser = user as
    | { organization_role?: string; role?: string }
    | null
    | undefined;
  const orgRole = String(
    authUser?.organization_role || authUser?.role || "",
  ).toLowerCase();
  const wsRole = String(currentWorkspaceRole || "").toLowerCase();
  const isOrgAdmin = orgRole === "owner" || orgRole === "admin";
  const isWsAdmin =
    wsRole === "workspace_admin" ||
    wsRole === "workspace admin" ||
    wsRole === "admin" ||
    (typeof wsLevel === "number" && wsLevel >= 8);
  const canApply = isOrgAdmin || isWsAdmin;
  const isViewer =
    !isOrgAdmin &&
    (wsRole === "workspace_viewer" ||
      wsRole === "workspace viewer" ||
      wsRole === "viewer" ||
      wsLevel === 1 ||
      (!wsRole &&
        typeof wsLevel !== "number" &&
        (orgRole === "viewer" || orgRole === "member_view_only")));
  const canPlan = !isViewer;

  const stateQuery = useWorkspaceConfigState(currentWorkspaceId);
  const pendingQuery = usePendingConfigPlans(currentWorkspaceId);
  const appliedQuery = useAppliedConfigPlans(currentWorkspaceId);
  const createRollback = useCreateRollbackPlan();

  const urlPlanRef = searchParams.get("plan");
  const [selectedPlanRef, setSelectedPlanRef] = useState<string | null>(null);
  const [promoteOpen, setPromoteOpen] = useState(false);
  const [recentPromotedPlan, setRecentPromotedPlan] =
    useState<ConfigPlan | null>(null);
  const [rollbackTarget, setRollbackTarget] = useState<ConfigPlan | null>(null);

  const activePlanRef = selectedPlanRef ?? urlPlanRef;
  const planDrawerOpen = Boolean(activePlanRef);

  const openPlan = (ref: string) => {
    setSelectedPlanRef(ref);
  };

  const closePlan = () => {
    setSelectedPlanRef(null);
    if (urlPlanRef) {
      const next = new URLSearchParams(searchParams);
      next.delete("plan");
      setSearchParams(next, { replace: true });
    }
  };

  const pendingPlans = pendingQuery.data?.results ?? [];
  const appliedPlans = useMemo(
    () => appliedQuery.data?.results ?? [],
    [appliedQuery.data?.results],
  );
  const managedItems = stateQuery.data?.items ?? [];
  const workspacesLoaded = Array.isArray(rawWorkspaces);
  const otherWorkspacesCount = workspaces.filter(
    (w) => w.id !== currentWorkspaceId,
  ).length;
  const serverLatestPromote = useMemo(
    () =>
      appliedPlans.find(
        (plan) => plan.origin === "promote" && plan.status === "applied",
      ) ?? null,
    [appliedPlans],
  );
  // Clear optimistic promote state once the server's applied plans list has
  // reconciled (either containing that ref or a newer promote / rollback).
  useEffect(() => {
    if (!recentPromotedPlan) return;
    const reconciled =
      recentPromotedPlan.workspace.id !== currentWorkspaceId ||
      appliedPlans.some((plan) => plan.ref === recentPromotedPlan.ref) ||
      (serverLatestPromote != null &&
        serverLatestPromote.ref !== recentPromotedPlan.ref &&
        Boolean(
          serverLatestPromote.applied_at &&
            recentPromotedPlan.applied_at &&
            serverLatestPromote.applied_at >= recentPromotedPlan.applied_at,
        ));
    if (reconciled) {
      setRecentPromotedPlan(null);
    }
  }, [
    recentPromotedPlan,
    currentWorkspaceId,
    appliedPlans,
    serverLatestPromote,
  ]);
  const lastPromotePlan = useMemo(() => {
    if (
      recentPromotedPlan &&
      recentPromotedPlan.workspace.id === currentWorkspaceId &&
      recentPromotedPlan.status === "applied" &&
      !appliedPlans.some((plan) => plan.ref === recentPromotedPlan.ref)
    ) {
      return recentPromotedPlan;
    }
    return serverLatestPromote;
  }, [
    recentPromotedPlan,
    currentWorkspaceId,
    appliedPlans,
    serverLatestPromote,
  ]);

  const handleConfirmRollback = async () => {
    if (!rollbackTarget) return;
    try {
      const rbPlan = await createRollback.mutateAsync(rollbackTarget.ref);
      setRollbackTarget(null);
      openPlan(rbPlan.ref);
    } catch (err) {
      enqueueSnackbar(formatWorkspaceConfigError(err), { variant: "error" });
      setRollbackTarget(null);
    }
  };

  return (
    <Section
      title="Workspace settings as code"
      description="Prompts · plan, apply, promote"
      actions={
        <Stack direction="row" spacing={1}>
          {pendingPlans.length > 0 && (
            <Button
              size="small"
              variant="outlined"
              onClick={() => openPlan(pendingPlans[0].ref)}
              startIcon={
                <Iconify icon="solar:document-text-linear" width={14} />
              }
            >
              Review a plan
            </Button>
          )}
          <Tooltip
            title={
              !canPlan
                ? "Viewers cannot create promote plans."
                : otherWorkspacesCount === 0
                  ? "Create another workspace in this organization to promote settings."
                  : ""
            }
          >
            <span>
              <Button
                size="small"
                variant="outlined"
                disabled={!canPlan || otherWorkspacesCount === 0}
                onClick={() => setPromoteOpen(true)}
                startIcon={
                  <Iconify icon="solar:upload-minimalistic-linear" width={14} />
                }
              >
                Promote from…
              </Button>
            </span>
          </Tooltip>
        </Stack>
      }
    >
      <CodeBlock code={buildSettingsCommands(workspaceName)} />
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          mt: 1,
          display: "block",
        }}
      >
        Profile = workspace · never deploys your agent
      </Typography>
      {canPlan && workspacesLoaded && otherWorkspacesCount === 0 && (
        <Typography
          data-testid="promote-disabled-hint"
          sx={{
            typography: "s3",
            color: "text.secondary",
            mt: 1,
            display: "block",
          }}
        >
          Promote from… is disabled because this organization only has one
          workspace. Create another workspace to promote settings between them.
        </Typography>
      )}
      {lastPromotePlan && (
        <Box
          data-testid="last-promote-receipt"
          sx={{
            mt: 2,
            px: 1.75,
            py: 1.25,
            borderRadius: 1,
            border: 1,
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            flexWrap="wrap"
            useFlexGap
            spacing={1}
          >
            <Stack spacing={0.25} sx={{ minWidth: 0, flex: 1 }}>
              <Typography
                sx={{
                  typography: "s2",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                {`Last promoted from ${lastPromotePlan.source_workspace?.name ?? "another workspace"} · ${formatRelativeTime(lastPromotePlan.applied_at ?? lastPromotePlan.created_at)}`}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {`Plan ${lastPromotePlan.ref} · ${lastPromotePlan.changes.length === 1 ? "1 change" : `${lastPromotePlan.changes.length} changes`} · CLI undo: `}
                <Box component="code" sx={{ fontFamily: "monospace" }}>
                  {`fagi settings rollback --profile ${formatProfileSlug(lastPromotePlan.workspace.name)} --plan ${lastPromotePlan.ref}`}
                </Box>
              </Typography>
            </Stack>
            <Stack direction="row" spacing={1} alignItems="center">
              <Button
                size="small"
                variant="outlined"
                onClick={() => openPlan(lastPromotePlan.ref)}
              >
                Inspect plan
              </Button>
              {lastPromotePlan.can_rollback && canPlan && (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => setRollbackTarget(lastPromotePlan)}
                >
                  Undo promote
                </Button>
              )}
            </Stack>
          </Stack>
        </Box>
      )}

      <Typography sx={{ typography: "m3", fontWeight: 600, mt: 2.5, mb: 0.75 }}>
        The file
      </Typography>
      <CodeBlock code={SETTINGS_YAML_SAMPLE} />
      <Typography
        sx={{
          typography: "s3",
          color: "text.tertiary",
          mt: 1,
          display: "block",
        }}
      >
        No workspace key in the file — your profile selects the target
        workspace.
      </Typography>

      {pendingPlans.length > 0 && (
        <Box sx={{ mt: 2.5 }}>
          <Typography sx={{ typography: "m3", fontWeight: 600, mb: 0.75 }}>
            Plans waiting
          </Typography>
          <TableContainer>
            <Table size="small" aria-label="Plans waiting">
              <TableHead>
                <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                  <TableCell sx={{ width: 150 }}>Plan</TableCell>
                  <TableCell>Summary</TableCell>
                  <TableCell sx={{ width: 120 }}>State</TableCell>
                  <TableCell sx={{ width: 130 }}>Created</TableCell>
                  <TableCell align="right" sx={{ width: 100 }} />
                </TableRow>
              </TableHead>
              <TableBody>
                {pendingPlans.map((plan) => (
                  <TableRow
                    key={plan.id}
                    hover
                    sx={{ height: ROW_HEIGHT.default }}
                  >
                    <TableCell sx={{ fontFamily: "monospace" }}>
                      {plan.ref}
                    </TableCell>
                    <TableCell>
                      <Typography
                        component="span"
                        sx={{ typography: "s1", color: "text.primary" }}
                      >
                        {formatPlanSummaryLine(plan)}
                      </Typography>
                      {plan.source_label && (
                        <Typography
                          component="span"
                          sx={{
                            typography: "s3",
                            color: "text.tertiary",
                            ml: 1,
                          }}
                        >
                          {plan.source_label}
                        </Typography>
                      )}
                    </TableCell>
                    <TableCell>
                      <Typography
                        component="span"
                        sx={{
                          typography: "s1",
                          color: plan.is_stale
                            ? "status.warning.fg"
                            : "text.secondary",
                        }}
                      >
                        {plan.is_stale ? "Out of date" : "Ready"}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ color: "text.secondary" }}>
                      {formatRelativeTime(plan.created_at)}
                    </TableCell>
                    <TableCell align="right">
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={() => openPlan(plan.ref)}
                      >
                        Review
                      </Button>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}

      <Typography sx={{ typography: "m3", fontWeight: 600, mt: 2.5, mb: 0.75 }}>
        Settings the file manages
      </Typography>
      {stateQuery.isLoading ? (
        <ContentSkeleton
          variant="rows"
          rows={3}
          label="Loading managed settings"
        />
      ) : stateQuery.isError ? (
        <ErrorState
          title="Could not load managed settings"
          detail={formatWorkspaceConfigError(stateQuery.error)}
          onRetry={() => stateQuery.refetch()}
        />
      ) : managedItems.length === 0 ? (
        <Typography sx={{ typography: "s1", color: "text.tertiary", py: 1 }}>
          No settings managed by a file in this workspace yet. Run{" "}
          <Box component="span" sx={{ fontFamily: "monospace" }}>
            fagi settings plan
          </Box>{" "}
          to start.
        </Typography>
      ) : (
        <TableContainer>
          <Table size="small" aria-label="Settings the file manages">
            <TableHead>
              <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                <TableCell>Setting</TableCell>
                <TableCell sx={{ width: 140 }}>Kind</TableCell>
                <TableCell sx={{ width: 140 }}>State</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {managedItems.map((item) => (
                <TableRow
                  key={`${item.kind}/${item.key}`}
                  hover
                  sx={{ height: ROW_HEIGHT.default }}
                >
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {`${item.kind}/${item.key}`}
                  </TableCell>
                  <TableCell sx={{ color: "text.secondary" }}>
                    {KIND_LABEL[item.kind] ?? item.kind}
                  </TableCell>
                  <TableCell>{renderManagedState(item)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </TableContainer>
      )}

      <Typography sx={{ typography: "m3", fontWeight: 600, mt: 2.5, mb: 0.75 }}>
        Recent changes
      </Typography>
      {appliedQuery.isLoading ? (
        <ContentSkeleton
          variant="rows"
          rows={3}
          label="Loading recent changes"
        />
      ) : appliedQuery.isError ? (
        <ErrorState
          title="Could not load recent changes"
          detail={formatWorkspaceConfigError(appliedQuery.error)}
          onRetry={() => appliedQuery.refetch()}
        />
      ) : appliedPlans.length === 0 ? (
        <Typography sx={{ typography: "s1", color: "text.tertiary", py: 1 }}>
          No settings plans have been applied in this workspace yet.
        </Typography>
      ) : (
        <Box sx={{ pb: 8 }}>
          <TableContainer>
            <Table size="small" aria-label="Recent changes">
              <TableHead>
                <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                  <TableCell sx={{ width: 150 }}>Change</TableCell>
                  <TableCell>What</TableCell>
                  <TableCell sx={{ width: 150 }}>Who</TableCell>
                  <TableCell sx={{ width: 110 }}>When</TableCell>
                  <TableCell align="right" sx={{ width: 184 }} />
                </TableRow>
              </TableHead>
              <TableBody>
                {appliedPlans.map((plan) => {
                  const what = formatPlanWhat(plan);
                  const actorName =
                    plan.applied_by?.name ?? plan.created_by?.name ?? "—";
                  const isPartial = plan.status === "partially_applied";
                  return (
                    <TableRow
                      key={plan.id}
                      hover
                      sx={{ height: ROW_HEIGHT.default }}
                    >
                      <TableCell sx={{ fontFamily: "monospace" }}>
                        <Link
                          component="button"
                          type="button"
                          underline="hover"
                          color="inherit"
                          onClick={() => openPlan(plan.ref)}
                          sx={{ fontFamily: "monospace" }}
                        >
                          {plan.ref}
                        </Link>
                      </TableCell>
                      <TableCell>
                        <Stack
                          direction="row"
                          spacing={1}
                          alignItems="center"
                          flexWrap="wrap"
                          useFlexGap
                        >
                          <Typography
                            component="span"
                            sx={{ typography: "s1", color: "text.primary" }}
                          >
                            {what.heading}
                          </Typography>
                          {isPartial && (
                            <StatusBadge
                              role="warning"
                              variant="dot"
                              label="Partial"
                            />
                          )}
                          <Typography
                            component="span"
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {what.detail}
                          </Typography>
                        </Stack>
                      </TableCell>
                      <TableCell
                        sx={{ maxWidth: 150, color: "text.secondary" }}
                      >
                        <Tooltip title={actorName} placement="top">
                          <Typography
                            noWrap
                            sx={{ typography: "s1", color: "text.secondary" }}
                          >
                            {actorName}
                          </Typography>
                        </Tooltip>
                      </TableCell>
                      <TableCell sx={{ color: "text.secondary" }}>
                        {formatRelativeTime(plan.applied_at ?? plan.created_at)}
                      </TableCell>
                      <TableCell align="right">
                        {isPartial ? (
                          <Stack
                            direction="row"
                            spacing={1}
                            justifyContent="flex-end"
                          >
                            <Button
                              size="small"
                              variant="outlined"
                              onClick={() => openPlan(plan.ref)}
                            >
                              Inspect
                            </Button>
                            {plan.can_rollback && canPlan && (
                              <Button
                                size="small"
                                variant="outlined"
                                onClick={() => setRollbackTarget(plan)}
                              >
                                Roll back
                              </Button>
                            )}
                          </Stack>
                        ) : plan.can_rollback && canPlan ? (
                          <Button
                            size="small"
                            variant="outlined"
                            onClick={() => setRollbackTarget(plan)}
                          >
                            Roll back
                          </Button>
                        ) : (
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {plan.origin === "rollback" ? "Rolled back" : "—"}
                          </Typography>
                        )}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          </TableContainer>
        </Box>
      )}

      <PlanDrawer
        open={planDrawerOpen}
        workspaceId={currentWorkspaceId}
        planRef={activePlanRef}
        canApply={canApply}
        onClose={closePlan}
      />

      <PromoteDrawer
        open={promoteOpen}
        targetWorkspaceId={currentWorkspaceId}
        targetWorkspaceName={workspaceName}
        workspaces={workspaces}
        canApply={canApply}
        onClose={() => setPromoteOpen(false)}
        onPromoted={(promotedPlan) => {
          if (promotedPlan.status === "applied") {
            setRecentPromotedPlan(promotedPlan);
          }
        }}
      />

      {rollbackTarget && (
        <ConfirmDialog
          open
          onClose={() => setRollbackTarget(null)}
          title={`Roll back ${rollbackTarget.ref}?`}
          content={
            <Stack spacing={1.25}>
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {`Creates a rollback plan that restores ${rollbackTarget.workspace.name} to before this change. Review and apply it next.`}
              </Typography>
              <CodeBlock
                code={`fagi settings rollback --profile ${formatProfileSlug(rollbackTarget.workspace.name)} --plan ${rollbackTarget.ref}`}
              />
            </Stack>
          }
          action={
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={createRollback.isPending}
              onClick={handleConfirmRollback}
            >
              {createRollback.isPending ? "Creating…" : "Review rollback"}
            </Button>
          }
        />
      )}
    </Section>
  );
}
