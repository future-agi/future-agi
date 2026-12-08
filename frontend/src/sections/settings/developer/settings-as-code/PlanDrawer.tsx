import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Drawer,
  FormControlLabel,
  IconButton,
  Stack,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import ChangeDiffTable from "./ChangeDiffTable";
import { formatWorkspaceConfigError } from "./errorMessages";
import { formatProfileSlug } from "./examples";
import type { ConfigPlan } from "./api";
import { useApplyConfigPlan, useConfigPlanDetail } from "./hooks";

interface PlanDrawerProps {
  open: boolean;
  workspaceId: string | null;
  planRef: string | null;
  canApply: boolean;
  onClose: () => void;
  onApplied?: (plan: ConfigPlan) => void;
}

function buildPartialBanner(plan: ConfigPlan): string | null {
  if (plan.status !== "partially_applied" && plan.status !== "failed") {
    return null;
  }
  const total = plan.changes.length;
  const appliedCount = plan.results.filter(
    (r) => r.status === "applied",
  ).length;
  const failedItem = plan.results.find((r) => r.status === "failed");
  if (!failedItem) {
    return `${appliedCount} of ${total} applied · stopped before finishing · plan again`;
  }
  const detail = failedItem.message || "could not apply this setting";
  return `${appliedCount} of ${total} applied · ${failedItem.kind}/${failedItem.key}: ${detail} · plan again`;
}

function drawerTitle(plan: ConfigPlan): string {
  if (plan.origin === "promote" && plan.source_workspace) {
    return `Promote ${plan.source_workspace.name} → ${plan.workspace.name}`;
  }
  if (plan.origin === "rollback") {
    return `Rollback ${plan.source_plan_ref ?? plan.ref} · profile ${formatProfileSlug(plan.workspace.name)}`;
  }
  return `Plan ${plan.ref} · profile ${formatProfileSlug(plan.workspace.name)}`;
}

function drawerSubtitle(plan: ConfigPlan): string {
  if (plan.origin === "promote") {
    return plan.source_label
      ? `Settings that differ · ${plan.source_label}`
      : "Settings that differ";
  }
  const label = plan.source_label || "from settings file";
  return `${plan.workspace.name} · ${label}`;
}

export default function PlanDrawer({
  open,
  workspaceId,
  planRef,
  canApply,
  onClose,
  onApplied,
}: PlanDrawerProps) {
  const isOpen = open && Boolean(planRef);
  const covered = useDrawerCovered(isOpen);

  const [ackIrreversible, setAckIrreversible] = useState(false);
  const [applyError, setApplyError] = useState<string | null>(null);
  const [appliedOverride, setAppliedOverride] = useState<ConfigPlan | null>(
    null,
  );

  const {
    data: fetchedPlan,
    isLoading,
    isError,
    error,
    refetch,
  } = useConfigPlanDetail(workspaceId, planRef, isOpen);

  const applyMutation = useApplyConfigPlan();

  useEffect(() => {
    setAckIrreversible(false);
    setApplyError(null);
    setAppliedOverride(null);
  }, [planRef, open]);

  const plan = appliedOverride ?? fetchedPlan ?? null;
  const isPending = plan?.status === "pending";
  const isApplied = plan?.status === "applied";
  const isStale = Boolean(isPending && plan?.is_stale);
  const partialBanner = plan ? buildPartialBanner(plan) : null;
  const hasIrreversible = Boolean(plan?.has_irreversible);
  const hasChanges = Boolean(plan && plan.changes.length > 0);

  const canSubmit =
    Boolean(plan) &&
    isPending &&
    !isStale &&
    hasChanges &&
    canApply &&
    (!hasIrreversible || ackIrreversible) &&
    !applyMutation.isPending;

  const handleApply = async () => {
    if (!plan) return;
    setApplyError(null);
    try {
      const updated = await applyMutation.mutateAsync({
        ref: plan.ref,
        acknowledgeIrreversible: ackIrreversible,
      });
      setAppliedOverride(updated);
      if (updated.status === "applied") {
        enqueueSnackbar(`Applied ${updated.ref} to ${updated.workspace.name}`, {
          variant: "success",
        });
      }
      onApplied?.(updated);
    } catch (err) {
      setApplyError(formatWorkspaceConfigError(err));
      refetch();
    }
  };

  const profileSlug = formatProfileSlug(plan?.workspace.name);

  return (
    <Drawer
      anchor="right"
      open={isOpen}
      onClose={onClose}
      sx={coveredDrawerSx(covered)}
      PaperProps={{
        sx: {
          width: { xs: "100%", sm: 760 },
          maxWidth: "100%",
        },
      }}
    >
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              noWrap
              sx={{ typography: "m1", fontWeight: 600, color: "text.primary" }}
            >
              {plan ? drawerTitle(plan) : `Plan ${planRef ?? ""}`}
            </Typography>
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.secondary",
                display: "block",
              }}
            >
              {plan
                ? drawerSubtitle(plan)
                : "Profile = workspace · never deploys your agent"}
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Stack
          spacing={2}
          sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}
        >
          {isLoading && (
            <ContentSkeleton variant="panel" label="Loading plan" />
          )}

          {isError && (
            <ErrorState
              title="Could not load this plan"
              detail={formatWorkspaceConfigError(error)}
              onRetry={() => refetch()}
            />
          )}

          {plan && (
            <>
              {isStale && (
                <Alert severity="warning" sx={{ typography: "s1" }}>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                    Out of date · run fagi settings plan again
                  </Typography>
                  {plan.stale_items.length > 0 && (
                    <Stack spacing={0.25} sx={{ mt: 0.75 }}>
                      {plan.stale_items.map((item) => (
                        <Typography
                          key={`${item.kind}/${item.key}`}
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          <Box
                            component="span"
                            sx={{ fontFamily: "monospace", mr: 0.75 }}
                          >
                            {`${item.kind}/${item.key}`}
                          </Box>
                          {item.reason}
                        </Typography>
                      ))}
                    </Stack>
                  )}
                </Alert>
              )}

              {partialBanner && (
                <Alert severity="error" sx={{ typography: "s1" }}>
                  {partialBanner}
                </Alert>
              )}

              {applyError && (
                <Alert severity="error" sx={{ typography: "s1" }}>
                  {applyError}
                </Alert>
              )}

              {isApplied && (
                <Alert severity="success" sx={{ typography: "s1" }}>
                  {`Applied to ${plan.workspace.name}.`}
                </Alert>
              )}

              <ChangeDiffTable
                changes={plan.changes}
                summary={plan.summary}
                results={plan.results}
              />

              {hasIrreversible && isPending && (
                <FormControlLabel
                  sx={{ "& .MuiFormControlLabel-label": { typography: "s1" } }}
                  control={
                    <Checkbox
                      size="small"
                      checked={ackIrreversible}
                      disabled={isStale}
                      onChange={(e) => setAckIrreversible(e.target.checked)}
                    />
                  }
                  label="I understand one change is irreversible"
                />
              )}

              {!canApply && isPending && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Only a workspace admin or organization admin can apply plans.
                </Typography>
              )}
            </>
          )}
        </Stack>

        {plan && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.5}
            sx={{
              px: 2.5,
              py: 1.5,
              borderTop: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.secondary",
                fontFamily: isApplied ? undefined : "monospace",
                flex: 1,
                minWidth: 0,
              }}
            >
              {isApplied
                ? `Applied to ${plan.workspace.name}`
                : `fagi settings apply --profile ${profileSlug} --plan ${plan.ref}`}
            </Typography>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={!canSubmit}
              onClick={handleApply}
            >
              {applyMutation.isPending
                ? "Applying…"
                : isApplied
                  ? "Applied"
                  : `Apply to ${plan.workspace.name}`}
            </Button>
          </Stack>
        )}
      </Box>
    </Drawer>
  );
}
