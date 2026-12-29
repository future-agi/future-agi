import React, { useCallback, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { ShareDialog } from "src/components/share-dialog";
import useDialogGeneration, {
  useGenerationReset,
} from "src/components/share-dialog/useDialogGeneration";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  RUN_SHARE_EXPIRY_DAYS,
  isRunShareable,
  resolveRunShareUrl,
  hasActiveShareMutation,
  useCreateRunShare,
  useRevokeRunShare,
  useRunShare,
  useRunShareMutationState,
} from "src/api/simulate-environments/runShare";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { fDateLocal, fDateTimeLocal } from "src/utils/format-time";
import {
  RUN_SHARE_ACTION,
  RUN_SHARE_COPY,
  RUN_SHARE_EXPIRY_OPTIONS,
  describeRunShareError,
  selectValueToExpiryDays,
} from "./runShare.constants";

const DEFAULT_EXPIRY_SELECT_VALUE = String(RUN_SHARE_EXPIRY_DAYS.THIRTY_DAYS);

export default function RunShareDialog({
  open,
  onClose,
  executionId,
  runStatus,
  runLabel = null,
  canManage: canManageProp,
  onShareChanged = null,
}) {
  const access = useSimulationAccess();
  const canManage =
    canManageProp !== undefined
      ? Boolean(canManageProp)
      : Boolean(access?.canRun);
  const isFinished = isRunShareable(runStatus);

  const [expiryValue, setExpiryValue] = useState(DEFAULT_EXPIRY_SELECT_VALUE);
  const [mutationError, setMutationError] = useState(null);

  const generation = useDialogGeneration(
    open,
    `${executionId ?? ""}|${isFinished ? "finished" : "active"}`,
  );

  const shareQuery = useRunShare(executionId, {
    enabled: Boolean(open && executionId && isFinished),
  });
  const createMutation = useCreateRunShare(executionId);
  const revokeMutation = useRevokeRunShare(executionId);
  const sharedMutation = useRunShareMutationState(executionId);

  useGenerationReset(generation, () => {
    setMutationError(null);
    if (!sharedMutation.isMutating) {
      createMutation.reset?.();
      revokeMutation.reset?.();
    }
  });

  const share = isFinished ? shareQuery.share : null;
  const shareUrl = isFinished ? resolveRunShareUrl(share) : null;
  const isCreating = createMutation.isPending || sharedMutation.isCreating;
  const isRevoking = revokeMutation.isPending || sharedMutation.isRevoking;
  const isMutating = isCreating || isRevoking || sharedMutation.isMutating;
  const isLoading = Boolean(isFinished && (shareQuery.isLoading || isMutating));
  const busy = isLoading || shareQuery.isFetching;
  const copyReady = Boolean(
    isFinished && shareUrl && !isLoading && !shareQuery.isError,
  );

  let statusText = RUN_SHARE_COPY.dialog.emptyLinkLabel;
  if (!isFinished) {
    statusText = RUN_SHARE_COPY.dialog.activeRunNotice;
  } else if (isCreating) {
    statusText = RUN_SHARE_COPY.dialog.creatingLabel;
  } else if (isRevoking) {
    statusText = RUN_SHARE_COPY.dialog.revokingLabel;
  } else if (shareQuery.isLoading) {
    statusText = RUN_SHARE_COPY.dialog.loadingLabel;
  }

  let notice = null;
  let onNoticeAction = null;
  if (!isFinished) {
    notice = { message: RUN_SHARE_COPY.dialog.activeRunNotice };
  } else if (shareQuery.isError) {
    notice = {
      message: describeRunShareError(shareQuery.error, RUN_SHARE_ACTION.LOAD),
      action: RUN_SHARE_COPY.dialog.retryAction,
    };
    onNoticeAction = () => {
      setMutationError(null);
      shareQuery.refetch();
    };
  } else if (mutationError) {
    notice = { message: mutationError };
  }

  const handleCreateOrRotate = useCallback(() => {
    if (
      !isFinished ||
      !canManage ||
      !executionId ||
      isMutating ||
      hasActiveShareMutation(executionId)
    ) {
      return;
    }
    const gen = generation.current;
    const hadExisting = Boolean(share);
    setMutationError(null);
    createMutation.mutate(
      {
        executionId,
        expiresInDays: selectValueToExpiryDays(expiryValue),
      },
      {
        onSuccess: (created) => {
          if (gen !== generation.current) return;
          enqueueSnackbar(
            hadExisting
              ? RUN_SHARE_COPY.dialog.rotatedToast
              : RUN_SHARE_COPY.dialog.createdToast,
            { variant: "success", autoHideDuration: 2500 },
          );
          onShareChanged?.(created ?? null);
        },
        onError: (error) => {
          if (gen !== generation.current) return;
          setMutationError(
            describeRunShareError(error, RUN_SHARE_ACTION.CREATE),
          );
        },
      },
    );
  }, [
    isFinished,
    canManage,
    executionId,
    isMutating,
    generation,
    share,
    createMutation,
    expiryValue,
    onShareChanged,
  ]);

  const handleRevoke = useCallback(() => {
    if (
      !isFinished ||
      !canManage ||
      !executionId ||
      !share ||
      isMutating ||
      hasActiveShareMutation(executionId)
    ) {
      return;
    }
    const gen = generation.current;
    setMutationError(null);
    revokeMutation.mutate(
      { executionId },
      {
        onSuccess: () => {
          if (gen !== generation.current) return;
          enqueueSnackbar(RUN_SHARE_COPY.dialog.revokedToast, {
            variant: "info",
            autoHideDuration: 2500,
          });
          onShareChanged?.(null);
        },
        onError: (error) => {
          if (gen !== generation.current) return;
          setMutationError(
            describeRunShareError(error, RUN_SHARE_ACTION.REVOKE),
          );
        },
      },
    );
  }, [
    isFinished,
    canManage,
    executionId,
    share,
    isMutating,
    generation,
    revokeMutation,
    onShareChanged,
  ]);

  const createdLabel = share?.created_at
    ? fDateTimeLocal(share.created_at)
    : null;
  const expiresLabel = share?.expires_at
    ? `${RUN_SHARE_COPY.dialog.expiresPrefix} ${fDateLocal(share.expires_at)}`
    : RUN_SHARE_COPY.dialog.neverExpires;

  return (
    <ShareDialog
      open={open}
      onClose={onClose}
      title={RUN_SHARE_COPY.dialog.title}
      subtitle={runLabel}
      linkState={{
        url: shareUrl,
        loading: isLoading,
        statusText,
        copyReady,
        generation,
        notice,
        onNoticeAction,
        noticeActionDisabled: busy,
      }}
    >
      {/* Read-only public scope summary */}
      <Box
        sx={{
          display: "flex",
          alignItems: "flex-start",
          gap: 1.25,
          p: 1.5,
          mb: 2,
          borderRadius: "8px",
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
        }}
      >
        <Box
          sx={{
            width: 28,
            height: 28,
            borderRadius: "6px",
            bgcolor: "background.overlay",
            border: "1px solid",
            borderColor: "divider",
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            flexShrink: 0,
            mt: 0.25,
          }}
        >
          <Iconify
            icon="solar:global-linear"
            width={16}
            sx={{ color: "text.secondary" }}
          />
        </Box>
        <Box sx={{ minWidth: 0 }}>
          <Typography
            sx={{ fontSize: 12, fontWeight: 600, color: "text.primary" }}
          >
            {RUN_SHARE_COPY.dialog.readOnlyHeading}
          </Typography>
          <Typography sx={{ fontSize: 12, color: "text.secondary", mt: 0.25 }}>
            {RUN_SHARE_COPY.dialog.readOnlyDescription}
          </Typography>
        </Box>
      </Box>

      {/* Active link details */}
      {isFinished && share && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          flexWrap="wrap"
          gap={1}
          sx={{
            px: 1.5,
            py: 1.25,
            mb: 2,
            borderRadius: "8px",
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
          }}
        >
          <Stack spacing={0.5} sx={{ minWidth: 0 }}>
            <StatusBadge
              status="active"
              label={RUN_SHARE_COPY.dialog.activeStatusLabel}
            />
            <Typography sx={{ fontSize: 12, color: "text.tertiary" }}>
              {[
                createdLabel
                  ? `${RUN_SHARE_COPY.dialog.createdPrefix} ${createdLabel}`
                  : null,
                expiresLabel,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          </Stack>
          {shareUrl && !isMutating && (
            <Button
              component="a"
              href={shareUrl}
              target="_blank"
              rel="noopener noreferrer"
              size="small"
              variant="text"
              endIcon={
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              }
            >
              {RUN_SHARE_COPY.dialog.openReportButton}
            </Button>
          )}
        </Stack>
      )}

      {/* Manage controls */}
      {isFinished && canManage && (
        <Stack spacing={1.5}>
          <TextField
            select
            size="small"
            fullWidth
            label={RUN_SHARE_COPY.dialog.expiryLabel}
            value={expiryValue}
            onChange={(event) => setExpiryValue(event.target.value)}
            disabled={isMutating}
            inputProps={{ "aria-label": RUN_SHARE_COPY.dialog.expiryLabel }}
          >
            {RUN_SHARE_EXPIRY_OPTIONS.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                {option.label}
              </MenuItem>
            ))}
          </TextField>

          <Stack
            direction="row"
            alignItems="center"
            justifyContent={share ? "space-between" : "flex-end"}
            spacing={1}
          >
            {share && (
              <Button
                size="small"
                variant="outlined"
                color="error"
                onClick={handleRevoke}
                disabled={isMutating}
                startIcon={
                  <Iconify icon="solar:trash-bin-trash-linear" width={15} />
                }
              >
                {isRevoking
                  ? RUN_SHARE_COPY.dialog.revokingButton
                  : RUN_SHARE_COPY.dialog.revokeButton}
              </Button>
            )}
            {share ? (
              <Button
                size="small"
                variant="outlined"
                onClick={handleCreateOrRotate}
                disabled={isMutating || shareQuery.isLoading}
                startIcon={<Iconify icon="solar:refresh-linear" width={15} />}
              >
                {isCreating
                  ? RUN_SHARE_COPY.dialog.rotatingButton
                  : RUN_SHARE_COPY.dialog.rotateButton}
              </Button>
            ) : (
              <Button
                size="small"
                variant="contained"
                onClick={handleCreateOrRotate}
                disabled={isMutating || shareQuery.isLoading}
                startIcon={
                  <Iconify icon="solar:link-minimalistic-2-linear" width={15} />
                }
              >
                {isCreating
                  ? RUN_SHARE_COPY.dialog.creatingButton
                  : RUN_SHARE_COPY.dialog.createButton}
              </Button>
            )}
          </Stack>
        </Stack>
      )}

      {isFinished && !canManage && (
        <Typography sx={{ fontSize: 12, color: "text.tertiary" }}>
          {RUN_SHARE_COPY.dialog.viewerHint}
        </Typography>
      )}
    </ShareDialog>
  );
}

RunShareDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  executionId: PropTypes.string,
  runStatus: PropTypes.string,
  runLabel: PropTypes.string,
  canManage: PropTypes.bool,
  onShareChanged: PropTypes.func,
};

/**
 * @typedef {object} RunShareButtonProps
 * @property {string} [executionId]
 * @property {string} [runStatus]
 * @property {string | null} [runLabel]
 * @property {boolean} [hideWhileActive]
 * @property {boolean} [canManage]
 * @property {boolean} [iconOnly]
 * @property {((share: object | null) => void) | null} [onShareChanged] Gets the new share, or null once it is revoked.
 */

/** @param {RunShareButtonProps} props */
export function RunShareButton({
  executionId,
  runStatus,
  runLabel = null,
  hideWhileActive = true,
  canManage,
  iconOnly = false,
  onShareChanged = null,
}) {
  const [dialogOpen, setDialogOpen] = useState(false);
  const shareable = isRunShareable(runStatus);

  if (!shareable && hideWhileActive) {
    return null;
  }

  const tooltipTitle = shareable
    ? RUN_SHARE_COPY.button.tooltipFinished
    : RUN_SHARE_COPY.button.tooltipActive;

  const trigger = iconOnly ? (
    <IconButton
      size="small"
      aria-label={RUN_SHARE_COPY.button.label}
      disabled={!shareable || !executionId}
      onClick={() => setDialogOpen(true)}
    >
      <Iconify icon="solar:share-linear" width={16} />
    </IconButton>
  ) : (
    <Button
      size="small"
      variant="outlined"
      disabled={!shareable || !executionId}
      onClick={() => setDialogOpen(true)}
      startIcon={<Iconify icon="solar:share-linear" width={15} />}
    >
      {RUN_SHARE_COPY.button.label}
    </Button>
  );

  return (
    <>
      <Tooltip title={tooltipTitle}>
        <span>{trigger}</span>
      </Tooltip>
      {shareable && (
        <RunShareDialog
          open={dialogOpen}
          onClose={() => setDialogOpen(false)}
          executionId={executionId}
          runStatus={runStatus}
          runLabel={runLabel}
          canManage={canManage}
          onShareChanged={onShareChanged}
        />
      )}
    </>
  );
}

RunShareButton.propTypes = {
  executionId: PropTypes.string,
  runStatus: PropTypes.string,
  runLabel: PropTypes.string,
  hideWhileActive: PropTypes.bool,
  canManage: PropTypes.bool,
  iconOnly: PropTypes.bool,
  onShareChanged: PropTypes.func,
};
