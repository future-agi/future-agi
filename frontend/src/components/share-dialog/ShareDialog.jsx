/* eslint-disable react/prop-types */
import React, { useState, useMemo, useCallback } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Dialog,
  DialogContent,
  IconButton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";
import { enqueueSnackbar } from "notistack";
import {
  useAddSharedLinkAccess,
  useRemoveSharedLinkAccess,
} from "src/api/shared-links";
import useDialogGeneration from "./useDialogGeneration";
import useShareLink from "./useShareLink";
import useShareAccess from "./useShareAccess";
import useCopyLink from "./useCopyLink";

/* ── AccessOption ─────────────────────────────── */

const AccessOption = ({
  icon,
  iconColor,
  label,
  description,
  selected,
  disabled,
  pending,
  unconfirmed,
  onClick,
}) => (
  <Box
    role="button"
    aria-pressed={selected ? "true" : "false"}
    aria-busy={pending ? "true" : undefined}
    aria-disabled={disabled ? "true" : undefined}
    tabIndex={disabled ? -1 : 0}
    onClick={disabled ? undefined : onClick}
    onKeyDown={(e) => {
      if (disabled || !onClick) return;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        onClick();
      }
    }}
    sx={{
      display: "flex",
      alignItems: "center",
      gap: 1.5,
      px: 1.5,
      py: 1.25,
      borderRadius: "6px",
      border: "1.5px solid",
      borderColor: selected ? "primary.main" : "divider",
      bgcolor: selected ? "action.hover" : "background.paper",
      cursor: disabled ? "not-allowed" : "pointer",
      opacity: disabled ? 0.6 : 1,
      transition: "all 120ms",
      "&:hover": { borderColor: selected ? "primary.main" : "text.disabled" },
    }}
  >
    <Box
      sx={{
        width: 32,
        height: 32,
        borderRadius: "8px",
        bgcolor: selected ? "status.discovery.bg" : "action.hover",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
      }}
    >
      <Iconify
        icon={icon}
        width={16}
        sx={{ color: selected ? "primary.main" : iconColor }}
      />
    </Box>
    <Box sx={{ flex: 1 }}>
      <Typography sx={{ fontSize: 12, fontWeight: 500, color: "text.primary" }}>
        {label}
      </Typography>
      <Typography
        sx={{ fontSize: 12, color: "text.disabled", lineHeight: "14px" }}
      >
        {description}
      </Typography>
    </Box>
    {pending ? (
      <Typography sx={{ fontSize: 12, color: "text.disabled", flexShrink: 0 }}>
        Updating…
      </Typography>
    ) : selected && unconfirmed ? (
      <Typography sx={{ fontSize: 12, color: "text.disabled", flexShrink: 0 }}>
        Last confirmed
      </Typography>
    ) : (
      selected && (
        <Iconify
          icon="solar:check-circle-bold"
          width={20}
          sx={{ color: "primary.main", flexShrink: 0 }}
        />
      )
    )}
  </Box>
);

/* ── ShareDialogFrame ─────────────────────────── */

export const ShareDialogFrame = ({
  open,
  onClose,
  title = "Share",
  subtitle = null,
  shareUrl = null,
  loading = false,
  statusText = "Share link not available",
  copyReady = false,
  generation = null,
  notice = null,
  onNoticeAction = null,
  noticeActionDisabled = false,
  children = null,
}) => {
  const copyGeneration = useDialogGeneration(
    open,
    `${generation?.current ?? ""}|${title ?? ""}|${shareUrl ?? ""}`,
  );
  const { copied, copy: handleCopy } = useCopyLink({
    url: shareUrl,
    ready: Boolean(copyReady),
    generation: copyGeneration,
  });

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      fullWidth
      PaperProps={{
        sx: {
          borderRadius: "12px",
          maxWidth: 560,
          overflow: "visible",
        },
      }}
    >
      <DialogContent sx={{ p: 0 }}>
        {/* ── Header ──────────────────────────── */}
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
          sx={{ px: 2.5, pt: 2.5, pb: 1.5 }}
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <Box
              sx={{
                width: 28,
                height: 28,
                borderRadius: "6px",
                bgcolor: "status.discovery.bg",
                display: "flex",
                alignItems: "center",
                justifyContent: "center",
              }}
            >
              <Iconify
                icon="solar:share-linear"
                width={16}
                sx={{ color: "primary.main" }}
              />
            </Box>
            <Box sx={{ minWidth: 0 }}>
              <Typography
                sx={{ fontSize: 12, fontWeight: 600, color: "text.primary" }}
              >
                {title}
              </Typography>
              {subtitle && (
                <Typography
                  noWrap
                  sx={{ fontSize: 12, color: "text.secondary" }}
                >
                  {subtitle}
                </Typography>
              )}
            </Box>
          </Stack>
          <IconButton
            size="small"
            aria-label="Close"
            onClick={onClose}
            sx={{ color: "text.disabled" }}
          >
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>

        <Box sx={{ px: 2.5, pb: 2.5 }}>
          {/* ── Copy Link ─────────────────────── */}
          <Box
            sx={{
              display: "flex",
              alignItems: "center",
              gap: 1,
              p: 1,
              bgcolor: "background.default",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              mb: 2,
            }}
          >
            <Iconify
              icon="solar:link-linear"
              width={16}
              sx={{ color: "text.disabled", flexShrink: 0 }}
            />
            {loading || !shareUrl ? (
              <Typography
                sx={{ flex: 1, fontSize: 12, color: "text.disabled" }}
              >
                {statusText}
              </Typography>
            ) : (
              // The link names its share token, so replay leaves it out.
              <Typography
                noWrap
                title={shareUrl}
                className={REPLAY_BLOCK_CLASS}
                sx={{
                  flex: 1,
                  fontSize: 12,
                  fontFamily: "monospace",
                  color: "text.secondary",
                  userSelect: "all",
                }}
              >
                {shareUrl}
              </Typography>
            )}
            <Button
              size="small"
              variant={copied ? "contained" : "outlined"}
              onClick={handleCopy}
              disabled={!copyReady}
              startIcon={
                <Iconify
                  icon={copied ? "solar:check-linear" : "solar:copy-linear"}
                  width={14}
                />
              }
              sx={{
                flexShrink: 0,
                ...(copied
                  ? {
                      bgcolor: "primary.main",
                      "&:hover": { bgcolor: "primary.dark" },
                    }
                  : { borderColor: "divider", color: "text.secondary" }),
              }}
            >
              {copied ? "Copied" : "Copy"}
            </Button>
          </Box>

          {notice && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              role="status"
              aria-live="polite"
              sx={{ mt: -1, mb: 2 }}
            >
              <Typography sx={{ flex: 1, fontSize: 12, color: "warning.dark" }}>
                {notice.message}
              </Typography>
              {notice.action && onNoticeAction && (
                <Button
                  size="small"
                  variant="text"
                  onClick={onNoticeAction}
                  disabled={noticeActionDisabled}
                  sx={{ textTransform: "none", fontSize: 12, flexShrink: 0 }}
                >
                  {notice.action}
                </Button>
              )}
            </Stack>
          )}

          {children}
        </Box>
      </DialogContent>
    </Dialog>
  );
};

/* ── TracerShareDialog ────────────────────────── */

const TracerShareDialog = ({ open, onClose, resourceType, resourceId }) => {
  const [emailInput, setEmailInput] = useState("");
  const [localEmails, setLocalEmails] = useState([]); // optimistic local ACL

  const generation = useDialogGeneration(
    open,
    `${resourceType ?? ""}|${resourceId ?? ""}`,
  );
  const link = useShareLink({ open, resourceType, resourceId, generation });
  const access = useShareAccess({
    shareLink: link.shareLink,
    linksUpdatedAt: link.linksUpdatedAt,
    linkBlocked: link.blocked,
    refetch: link.refetch,
    generation,
  });
  const { shareLink, loading } = link;
  const shareLinkReady = access.ready;

  // Only a token link is shareable: a dashboard page URL needs sign-in.
  const shareUrl = link.tokenUrl || null;
  const copyReady = Boolean(shareUrl) && !link.blocked && !access.settling;
  const statusText = link.generating
    ? "Generating share link..."
    : link.verifying
      ? "Checking share link..."
      : "Share link not available";

  const notice = link.notice || access.notice;
  const handleRetry = () => link.retry(access.clearUnknown);

  const addAccessMutation = useAddSharedLinkAccess();
  const removeAccessMutation = useRemoveSharedLinkAccess();

  const allEmails = useMemo(() => {
    const accessList = shareLink?.access_list || [];
    const backendEmails = accessList.map((e) => ({
      id: e.id,
      email: e.email,
      source: "server",
    }));
    const localOnly = localEmails
      .filter((e) => !backendEmails.some((b) => b.email === e))
      .map((e) => ({ id: e, email: e, source: "local" }));
    return [...backendEmails, ...localOnly];
  }, [shareLink, localEmails]);

  const handleAddEmail = useCallback(() => {
    const email = emailInput.trim().toLowerCase();
    if (!email || !email.includes("@")) {
      if (email)
        enqueueSnackbar("Enter a valid email address", { variant: "warning" });
      return;
    }
    if (allEmails.some((e) => e.email === email)) {
      enqueueSnackbar("Already shared with this email", { variant: "info" });
      setEmailInput("");
      return;
    }
    const linkId = shareLink?.id;
    if (!linkId || !shareLinkReady) {
      enqueueSnackbar(
        loading
          ? "Share link is still being generated"
          : "Share link isn't ready yet",
        { variant: "warning" },
      );
      return;
    }

    // Try backend, always add locally for instant feedback
    setLocalEmails((prev) => [...prev, email]);
    setEmailInput("");
    enqueueSnackbar(`Shared with ${email}`, {
      variant: "success",
      autoHideDuration: 2000,
    });

    addAccessMutation.mutate({ linkId, emails: [email] });
  }, [
    emailInput,
    allEmails,
    shareLink,
    shareLinkReady,
    loading,
    addAccessMutation,
  ]);

  const handleRemoveEmail = useCallback(
    (entry) => {
      if (entry.source === "local") {
        setLocalEmails((prev) => prev.filter((e) => e !== entry.email));
      } else if (shareLink?.id) {
        removeAccessMutation.mutate({
          linkId: shareLink.id,
          accessId: entry.id,
        });
      }
    },
    [shareLink, removeAccessMutation],
  );

  const handleKeyDown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      handleAddEmail();
    }
  };

  return (
    <ShareDialogFrame
      open={open}
      onClose={onClose}
      shareUrl={shareUrl}
      loading={loading}
      statusText={statusText}
      copyReady={copyReady}
      generation={generation}
      notice={notice}
      onNoticeAction={handleRetry}
      noticeActionDisabled={link.retryBusy || loading}
    >
      {/* ── Access Mode ───────────────────── */}
      <Typography
        sx={{
          fontSize: 12,
          fontWeight: 600,
          color: "text.disabled",
          mb: 1,
          textTransform: "none",
          letterSpacing: "0.5px",
        }}
      >
        Who can access
      </Typography>
      <Stack spacing={1} sx={{ mb: 2 }}>
        <AccessOption
          icon="solar:global-linear"
          iconColor="text.disabled"
          label="Anyone with the link"
          description="No sign-in required to view"
          selected={access.confirmedMode === "public"}
          pending={access.pendingMode === "public"}
          unconfirmed={access.accessUnknown}
          disabled={!shareLinkReady}
          onClick={() => access.changeMode("public")}
        />
        <AccessOption
          icon="solar:shield-keyhole-linear"
          iconColor="text.disabled"
          label="Restricted"
          description="Only people you add can view"
          selected={access.confirmedMode === "restricted"}
          pending={access.pendingMode === "restricted"}
          unconfirmed={access.accessUnknown}
          disabled={!shareLinkReady}
          onClick={() => access.changeMode("restricted")}
        />
      </Stack>

      {/* ── Invite People ─────────────────── */}
      <Typography
        sx={{
          fontSize: 12,
          fontWeight: 600,
          color: "text.disabled",
          mb: 1,
          textTransform: "none",
          letterSpacing: "0.5px",
        }}
      >
        Invite people
      </Typography>
      <Stack direction="row" spacing={1} sx={{ mb: 1 }}>
        <TextField
          size="small"
          fullWidth
          placeholder="name@email.com"
          value={emailInput}
          onChange={(e) => setEmailInput(e.target.value)}
          onKeyDown={handleKeyDown}
          InputProps={{
            sx: {
              fontSize: 12,
              borderRadius: "8px",
              bgcolor: "background.paper",
            },
            startAdornment: (
              <Iconify
                icon="solar:letter-linear"
                width={16}
                sx={{ color: "text.disabled", mr: 0.75 }}
              />
            ),
          }}
        />
        <Button
          variant="contained"
          size="small"
          onClick={handleAddEmail}
          disabled={!emailInput.trim() || !shareLinkReady}
          sx={{
            flexShrink: 0,
            bgcolor: "primary.main",
            "&:hover": { bgcolor: "primary.dark" },
            "&.Mui-disabled": { bgcolor: "action.disabledBackground" },
          }}
        >
          Invite
        </Button>
      </Stack>

      {/* ── People with access ────────────── */}
      {allEmails.length > 0 && (
        <Box
          sx={{
            mt: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            overflow: "hidden",
          }}
        >
          <Typography
            sx={{
              fontSize: 12,
              fontWeight: 600,
              color: "text.disabled",
              textTransform: "none",
              letterSpacing: "0.5px",
              px: 1.5,
              py: 0.75,
              bgcolor: "background.default",
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            People with access ({allEmails.length})
          </Typography>
          {allEmails.map((entry) => (
            <Stack
              key={entry.id}
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              sx={{
                px: 1.5,
                py: 0.75,
                borderBottom: "1px solid",
                borderColor: "divider",
                "&:last-child": { borderBottom: "none" },
                "&:hover": { bgcolor: "background.default" },
              }}
            >
              <Stack direction="row" alignItems="center" spacing={1}>
                <Box
                  sx={{
                    width: 26,
                    height: 26,
                    borderRadius: "50%",
                    background:
                      "linear-gradient(135deg, #573fcc 0%, #7c5ce7 100%)",
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "center",
                    color: "white",
                    fontSize: 12,
                    fontWeight: 600,
                  }}
                >
                  {entry.email[0].toUpperCase()}
                </Box>
                <Box>
                  <Typography
                    sx={{
                      fontSize: 12,
                      color: "text.primary",
                      lineHeight: "16px",
                    }}
                  >
                    {entry.email}
                  </Typography>
                  <Typography sx={{ fontSize: 12, color: "text.disabled" }}>
                    Can view
                  </Typography>
                </Box>
              </Stack>
              <Tooltip title="Remove access">
                <IconButton
                  size="small"
                  aria-label={`Remove access for ${entry.email}`}
                  onClick={() => handleRemoveEmail(entry)}
                  sx={{ opacity: 0.4, "&:hover": { opacity: 1 } }}
                >
                  <Iconify icon="solar:close-linear" width={14} />
                </IconButton>
              </Tooltip>
            </Stack>
          ))}
        </Box>
      )}
    </ShareDialogFrame>
  );
};

/* ── ShareDialog ──────────────────────────────── */

const ShareDialog = ({
  open,
  onClose,
  resourceType,
  resourceId,
  linkState,
  title,
  subtitle,
  children,
}) => {
  if (linkState) {
    return (
      <ShareDialogFrame
        open={open}
        onClose={onClose}
        title={title}
        subtitle={subtitle}
        shareUrl={linkState.url}
        loading={linkState.loading}
        statusText={linkState.statusText}
        copyReady={linkState.copyReady}
        generation={linkState.generation}
        notice={linkState.notice}
        onNoticeAction={linkState.onNoticeAction}
        noticeActionDisabled={linkState.noticeActionDisabled}
      >
        {children}
      </ShareDialogFrame>
    );
  }

  return (
    <TracerShareDialog
      open={open}
      onClose={onClose}
      resourceType={resourceType}
      resourceId={resourceId}
    />
  );
};

ShareDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  resourceType: PropTypes.string,
  resourceId: PropTypes.string,
  linkState: PropTypes.shape({
    url: PropTypes.string,
    loading: PropTypes.bool,
    statusText: PropTypes.string,
    copyReady: PropTypes.bool,
    generation: PropTypes.object,
    notice: PropTypes.shape({
      message: PropTypes.string.isRequired,
      action: PropTypes.string,
    }),
    onNoticeAction: PropTypes.func,
    noticeActionDisabled: PropTypes.bool,
  }),
  title: PropTypes.string,
  subtitle: PropTypes.node,
  children: PropTypes.node,
};

export default ShareDialog;
