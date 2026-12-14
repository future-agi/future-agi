import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Drawer,
  FormControlLabel,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import ChangeDiffTable from "./ChangeDiffTable";
import { formatWorkspaceConfigError } from "./errorMessages";
import type { ConfigPlan } from "./api";
import { useApplyConfigPlan, useCreatePromotePlan } from "./hooks";

export interface WorkspaceOption {
  id: string;
  name: string;
  display_name?: string;
}

interface PromoteDrawerProps {
  open: boolean;
  targetWorkspaceId: string | null;
  targetWorkspaceName: string;
  workspaces: WorkspaceOption[];
  canApply: boolean;
  onClose: () => void;
  onPromoted?: (plan: ConfigPlan) => void;
}

export default function PromoteDrawer({
  open,
  targetWorkspaceId,
  targetWorkspaceName,
  workspaces,
  canApply,
  onClose,
  onPromoted,
}: PromoteDrawerProps) {
  const covered = useDrawerCovered(open);

  const sourceOptions = workspaces.filter((ws) => ws.id !== targetWorkspaceId);

  const [sourceWorkspaceId, setSourceWorkspaceId] = useState<string>("");
  const [plan, setPlan] = useState<ConfigPlan | null>(null);
  const [typedConfirm, setTypedConfirm] = useState("");
  const [ackIrreversible, setAckIrreversible] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const createPromote = useCreatePromotePlan();
  const applyMutation = useApplyConfigPlan();

  useEffect(() => {
    if (!open) {
      setSourceWorkspaceId("");
      setPlan(null);
      setTypedConfirm("");
      setAckIrreversible(false);
      setErrorMessage(null);
    }
  }, [open]);

  const handleSelectSource = async (nextSourceId: string) => {
    setSourceWorkspaceId(nextSourceId);
    setPlan(null);
    setTypedConfirm("");
    setAckIrreversible(false);
    setErrorMessage(null);
    if (!nextSourceId) return;

    try {
      const created = await createPromote.mutateAsync(nextSourceId);
      setPlan(created);
    } catch (err) {
      setErrorMessage(formatWorkspaceConfigError(err));
    }
  };

  const selectedSource = sourceOptions.find((w) => w.id === sourceWorkspaceId);
  const sourceName =
    plan?.source_workspace?.name ?? selectedSource?.name ?? "another workspace";

  const isApplied = plan?.status === "applied";
  const isPartial =
    plan?.status === "partially_applied" || plan?.status === "failed";
  const isStale = Boolean(plan?.status === "pending" && plan?.is_stale);
  const hasIrreversible = Boolean(plan?.has_irreversible);
  const hasChanges = Boolean(plan && plan.changes.length > 0);
  const nameMatches = typedConfirm.trim() === targetWorkspaceName;

  const canPromote =
    Boolean(plan) &&
    plan?.status === "pending" &&
    !isStale &&
    hasChanges &&
    canApply &&
    nameMatches &&
    (!hasIrreversible || ackIrreversible) &&
    !applyMutation.isPending;

  const handlePromote = async () => {
    if (!plan) return;
    setErrorMessage(null);
    try {
      const applied = await applyMutation.mutateAsync({
        ref: plan.ref,
        acknowledgeIrreversible: ackIrreversible,
      });
      setPlan(applied);
      if (applied.status === "applied") {
        enqueueSnackbar(
          `Promoted settings from ${sourceName} to ${targetWorkspaceName}`,
          { variant: "success" },
        );
      }
      onPromoted?.(applied);
    } catch (err) {
      setErrorMessage(formatWorkspaceConfigError(err));
    }
  };

  return (
    <Drawer
      anchor="right"
      open={open}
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
              {`Promote ${sourceName} → ${targetWorkspaceName}`}
            </Typography>
            <Typography
              noWrap
              sx={{
                typography: "s3",
                color: "text.secondary",
                display: "block",
              }}
            >
              {plan?.source_label
                ? `Settings that differ · ${plan.source_label}`
                : "Copies last applied settings · never deploys your agent"}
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
          <TextField
            select
            size="small"
            label="Source workspace"
            value={sourceWorkspaceId}
            onChange={(e) => handleSelectSource(e.target.value)}
            disabled={createPromote.isPending || applyMutation.isPending}
            helperText="Copies the source workspace's last applied file-managed settings."
            InputLabelProps={{ shrink: true }}
            SelectProps={{
              displayEmpty: true,
              renderValue: (selected) => {
                const id = String(selected ?? "");
                if (!id) {
                  return (
                    <Box component="span" sx={{ color: "text.disabled" }}>
                      {sourceOptions.length === 0
                        ? "No other workspaces available"
                        : "Select source workspace"}
                    </Box>
                  );
                }
                return sourceOptions.find((w) => w.id === id)?.name ?? id;
              },
            }}
            sx={{ maxWidth: 340 }}
          >
            {sourceOptions.length === 0 && (
              <MenuItem value="" disabled>
                No other workspaces available
              </MenuItem>
            )}
            {sourceOptions.length > 0 && (
              <MenuItem value="" disabled>
                Select source workspace
              </MenuItem>
            )}
            {sourceOptions.map((ws) => (
              <MenuItem key={ws.id} value={ws.id}>
                {ws.name}
              </MenuItem>
            ))}
          </TextField>

          {createPromote.isPending && (
            <ContentSkeleton variant="panel" label="Computing promote diff" />
          )}

          {errorMessage && (
            <Alert severity="warning" sx={{ typography: "s1" }}>
              {errorMessage}
            </Alert>
          )}

          {plan && (
            <>
              {isStale && (
                <Alert severity="warning" sx={{ typography: "s1" }}>
                  Out of date · select the source workspace again to refresh the
                  diff
                </Alert>
              )}

              {isPartial && (
                <Alert severity="error" sx={{ typography: "s1" }}>
                  Promote stopped before every change applied. Review the
                  results below and plan again.
                </Alert>
              )}

              {isApplied && (
                <Alert severity="success" sx={{ typography: "s1" }}>
                  {`Promoted to ${targetWorkspaceName} · roll back from Recent changes.`}
                </Alert>
              )}

              <ChangeDiffTable
                changes={plan.changes}
                summary={plan.summary}
                results={plan.results}
              />

              {hasIrreversible && plan.status === "pending" && (
                <FormControlLabel
                  sx={{ "& .MuiFormControlLabel-label": { typography: "s1" } }}
                  control={
                    <Checkbox
                      size="small"
                      checked={ackIrreversible}
                      onChange={(e) => setAckIrreversible(e.target.checked)}
                    />
                  }
                  label="I understand one change is irreversible"
                />
              )}

              {!canApply && plan.status === "pending" && (
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Only a workspace admin or organization admin can promote into{" "}
                  {targetWorkspaceName}.
                </Typography>
              )}
            </>
          )}
        </Stack>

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
          {isApplied ? (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", flex: 1 }}
            >
              Promoted · roll back from Recent changes
            </Typography>
          ) : (
            <TextField
              size="small"
              value={typedConfirm}
              disabled={
                !plan ||
                plan.status !== "pending" ||
                isStale ||
                !hasChanges ||
                !canApply ||
                applyMutation.isPending
              }
              onChange={(e) => setTypedConfirm(e.target.value)}
              placeholder={`Type "${targetWorkspaceName}" to confirm`}
              inputProps={{
                "aria-label": `Type ${targetWorkspaceName} to confirm`,
              }}
              sx={{ flex: 1 }}
            />
          )}
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canPromote}
            onClick={handlePromote}
          >
            {applyMutation.isPending
              ? "Promoting…"
              : isApplied
                ? "Promoted"
                : `Promote to ${targetWorkspaceName}`}
          </Button>
        </Stack>
      </Box>
    </Drawer>
  );
}
