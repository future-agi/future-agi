import React, { useContext, useEffect, useCallback } from "react";
import PropTypes from "prop-types";
import { Chip, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "notistack";
import { TraceTopicContext } from "./traceTopicContext";

/* ── Icon button ── */

const HeaderButton = ({ icon, tooltip, onClick, disabled }) => (
  <Tooltip title={tooltip} arrow placement="bottom">
    <span style={{ display: "inline-flex" }}>
      <IconButton
        type="button"
        size="small"
        aria-label={tooltip}
        onClick={onClick}
        disabled={disabled}
      >
        <Iconify icon={icon} width={14} sx={{ color: "text.primary" }} />
      </IconButton>
    </span>
  </Tooltip>
);

HeaderButton.propTypes = {
  icon: PropTypes.string.isRequired,
  tooltip: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

/* ── Nav arrow button ── */

const NavButton = ({ icon, tooltip, onClick, disabled }) => (
  <Tooltip title={tooltip} arrow placement="bottom">
    <span style={{ display: "inline-flex" }}>
      <IconButton
        type="button"
        size="small"
        aria-label={tooltip}
        onClick={onClick}
        disabled={disabled}
      >
        <Iconify icon={icon} width={14} sx={{ color: "text.primary" }} />
      </IconButton>
    </span>
  </Tooltip>
);

NavButton.propTypes = {
  icon: PropTypes.string.isRequired,
  tooltip: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

/* ── DrawerHeader ─────────────────────────────────────── */

const DrawerHeader = ({
  open = true,
  closeOnEscape = true,
  traceId,
  onClose,
  onPrev,
  onNext,
  hasPrev = true,
  hasNext = true,
  // False while another view owns J and K (the Conversation transcript).
  // Escape still closes the drawer.
  navigationShortcuts = true,
  onFullscreen,
  isFullscreen = false,
  onOpenNewTab,
  onDownload,
  onShare,
  onDelete,
  canDelete = true,
  deleteDisabledReason = null,
  topic: topicProp = null,
}) => {
  // The trace's topic: given, or from the opener (TraceTopicContext).
  const openerTopic = useContext(TraceTopicContext);
  const topic = topicProp ?? openerTopic;
  // Keyboard shortcuts: J = next, K = prev, Esc = close. They belong to the
  // open drawer only: the persistent Drawer keeps this header mounted while
  // closed, and a document listener would otherwise act on the page behind it.
  const handleKeyDown = useCallback(
    (e) => {
      // A nested dialog or menu already handled it, or it is a browser/OS
      // shortcut (Cmd/Ctrl/Alt/Shift + key), not ours.
      if (
        e.defaultPrevented ||
        e.altKey ||
        e.ctrlKey ||
        e.metaKey ||
        e.shiftKey
      )
        return;
      // Don't trigger if user is typing in an input/textarea
      if (
        e.target.tagName === "INPUT" ||
        e.target.tagName === "TEXTAREA" ||
        e.target.isContentEditable
      )
        return;

      if (e.key === "Escape") {
        if (!closeOnEscape) return;
        e.preventDefault();
        onClose?.();
      } else if (!navigationShortcuts) {
        // Left unhandled so the view that owns J/K still receives them.
        return;
      } else if ((e.key === "j" || e.key === "J") && hasNext) {
        e.preventDefault();
        onNext?.();
      } else if ((e.key === "k" || e.key === "K") && hasPrev) {
        e.preventDefault();
        onPrev?.();
      }
    },
    [
      closeOnEscape,
      navigationShortcuts,
      onClose,
      onPrev,
      onNext,
      hasPrev,
      hasNext,
    ],
  );

  useEffect(() => {
    if (!open) return undefined;
    document.addEventListener("keydown", handleKeyDown);
    return () => document.removeEventListener("keydown", handleKeyDown);
  }, [open, handleKeyDown]);

  const handleCopy = () => {
    if (!traceId) return;
    navigator.clipboard.writeText(traceId).then(() => {
      enqueueSnackbar("Trace ID copied", {
        variant: "info",
        autoHideDuration: 1500,
      });
    });
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      justifyContent="space-between"
      sx={{
        px: 2,
        py: 1.5,
        bgcolor: "background.default",
        borderBottom: "1px solid",
        borderColor: "divider",
        flexShrink: 0,
        flexWrap: { xs: "wrap", sm: "nowrap" },
        rowGap: 1,
        minHeight: 48,
      }}
    >
      {/* ── Left: Trace ID + Copy + Nav arrows ── */}
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {/* Trace ID */}
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.25}
          sx={{ maxWidth: 280 }}
        >
          <Typography
            sx={{
              fontSize: 11,
              fontWeight: 500,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.primary",
              whiteSpace: "nowrap",
            }}
          >
            Trace ID :
          </Typography>
          <Typography
            noWrap
            sx={{
              fontSize: 11,
              fontFamily: "'IBM Plex Sans', sans-serif",
              color: "text.primary",
              whiteSpace: "nowrap",
            }}
          >
            {traceId || "-"}
          </Typography>
          <Tooltip title="Copy Trace ID" arrow placement="bottom">
            <IconButton
              type="button"
              size="small"
              aria-label="Copy Trace ID"
              onClick={handleCopy}
            >
              <Iconify
                icon="solar:copy-linear"
                width={11}
                sx={{ color: "text.secondary" }}
              />
            </IconButton>
          </Tooltip>
        </Stack>

        {/* Nav arrows */}
        <Stack direction="row" spacing={0.5}>
          <NavButton
            icon="solar:alt-arrow-up-linear"
            tooltip={
              navigationShortcuts ? "Previous trace (K)" : "Previous trace"
            }
            onClick={onPrev}
            disabled={!hasPrev}
          />
          <NavButton
            icon="solar:alt-arrow-down-linear"
            tooltip={navigationShortcuts ? "Next trace (J)" : "Next trace"}
            onClick={onNext}
            disabled={!hasNext}
          />
        </Stack>

        {topic?.name && (
          // The trace's topic, when the opener knows it (an Ask answer's row
          // in the Insights hub), leading to it, as the session drawer does.
          <Chip
            component={topic.href ? RouterLink : "div"}
            to={topic.href || undefined}
            clickable={Boolean(topic.href)}
            variant="outlined"
            size="small"
            icon={<Iconify icon="solar:widget-4-linear" width={13} />}
            label={`Topic: ${topic.name}`}
          />
        )}
      </Stack>

      {/* ── Right: Action buttons + Close ── */}
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {/* Action buttons group */}
        <Stack direction="row" spacing={0.5}>
          {onFullscreen && (
            <HeaderButton
              icon={
                isFullscreen
                  ? "solar:quit-full-screen-linear"
                  : "solar:full-screen-linear"
              }
              tooltip={isFullscreen ? "Exit fullscreen" : "Fullscreen"}
              onClick={onFullscreen}
            />
          )}
          {onOpenNewTab && (
            <HeaderButton
              icon="solar:arrow-right-up-linear"
              tooltip="Open in new tab"
              onClick={onOpenNewTab}
            />
          )}
          <HeaderButton
            icon="solar:download-minimalistic-linear"
            tooltip="Download raw data"
            onClick={onDownload}
          />
          {onShare && (
            <HeaderButton
              icon="solar:share-linear"
              tooltip="Share trace"
              onClick={onShare}
            />
          )}
          {onDelete && (
            <HeaderButton
              icon="solar:trash-bin-trash-linear"
              tooltip={
                !canDelete && deleteDisabledReason
                  ? deleteDisabledReason
                  : "Delete trace"
              }
              onClick={canDelete ? onDelete : undefined}
              disabled={!canDelete}
            />
          )}
        </Stack>

        {/* Close button */}
        <Tooltip
          title={closeOnEscape ? "Close (Esc)" : "Close"}
          arrow
          placement="bottom"
        >
          <IconButton
            type="button"
            size="small"
            aria-label={closeOnEscape ? "Close (Esc)" : "Close"}
            onClick={onClose}
          >
            <Iconify
              icon="solar:close-linear"
              width={14}
              sx={{ color: "text.primary" }}
            />
          </IconButton>
        </Tooltip>
      </Stack>
    </Stack>
  );
};

DrawerHeader.propTypes = {
  open: PropTypes.bool,
  // Off on the full-page trace view: there Close leaves the page, and Esc
  // did not navigate away before; Esc closes only the drawer.
  closeOnEscape: PropTypes.bool,
  traceId: PropTypes.string,
  projectId: PropTypes.string,
  onClose: PropTypes.func.isRequired,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
  navigationShortcuts: PropTypes.bool,
  onFullscreen: PropTypes.func,
  isFullscreen: PropTypes.bool,
  onOpenNewTab: PropTypes.func,
  onDownload: PropTypes.func,
  onShare: PropTypes.func,
  onDelete: PropTypes.func,
  canDelete: PropTypes.bool,
  deleteDisabledReason: PropTypes.string,
  // The trace's topic, shown as a chip leading to it: {name, href}. Without
  // one, the opener's (TraceTopicContext).
  topic: PropTypes.shape({ name: PropTypes.string, href: PropTypes.string }),
};

export default React.memo(DrawerHeader);
