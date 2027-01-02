/* eslint-disable react/prop-types */
import {
  Box,
  Button,
  DialogContent,
  Stack,
  Typography,
} from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { replayBlockProps } from "src/utils/replay-block";
import useDialogGeneration from "./useDialogGeneration";
import useCopyLink from "./useCopyLink";

// The share dialog's frame for a link the caller already manages (a run report):
// header, copy-link row and notice, with the caller's controls below.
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
    <ClosableDialog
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
          sx={{ px: 2.5, pt: 2.5, pb: 1.5, pr: 6 }}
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
                {...replayBlockProps()}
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
              variant="outlined"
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
                      borderColor: "primary.main",
                      color: "primary.main",
                      bgcolor: "action.selected",
                      "&:hover": {
                        borderColor: "primary.dark",
                        bgcolor: "action.selected",
                      },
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
                  sx={{ flexShrink: 0 }}
                >
                  {notice.action}
                </Button>
              )}
            </Stack>
          )}

          {children}
        </Box>
      </DialogContent>
    </ClosableDialog>
  );
};
