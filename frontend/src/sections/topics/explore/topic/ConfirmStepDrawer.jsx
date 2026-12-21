import React from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import SideDrawer from "src/components/side-drawer";
import { SampleLabel } from "../TopicsOverview";

// One fix plan step's confirm: exactly what the step creates, with the counts
// and credits the server gave, before anything is created. Topics read from
// a sampled report name that sample; a live topic has none. A step may add
// a picture above its rows (`visual`), fields or examples below them
// (`children`), a small note beside the buttons (`footNote`) and a second
// action on the left (`extraAction`, e.g. Remove alert).

export default function ConfirmStepDrawer({
  open,
  onClose,
  title,
  subtitle,
  projectId,
  sample,
  rows = [],
  visual = null,
  children = null,
  loading = false,
  loadError = null,
  onRetry,
  notice = null,
  error = null,
  busy = false,
  confirmLabel,
  confirmTip,
  confirmDisabled = false,
  onConfirm,
  footNote = null,
  extraAction = null,
}) {
  const confirm = (
    <Button
      size="small"
      variant="contained"
      color="primary"
      disabled={busy || loading || Boolean(loadError) || confirmDisabled}
      onClick={onConfirm}
    >
      {confirmLabel}
    </Button>
  );
  return (
    <SideDrawer
      open={open}
      onClose={busy ? undefined : onClose}
      size="sm"
      PaperProps={{ role: "dialog", "aria-label": title }}
    >
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="flex-start"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography variant="m2" component="h2" fontWeight={600}>
              {title}
            </Typography>
            {subtitle && (
              <Typography variant="s3" color="text.secondary" noWrap>
                {subtitle}
              </Typography>
            )}
          </Box>
          <IconButton
            aria-label="Close"
            size="small"
            disabled={busy}
            onClick={onClose}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, overflowY: "auto", px: 2.5, py: 2 }}>
          <Stack spacing={2}>
            {sample && (
              <Box>
                <SampleLabel projectId={projectId} sample={sample} />
              </Box>
            )}
            {loading ? (
              <Stack spacing={1} data-testid="step-drawer-loading">
                <Skeleton variant="text" width="80%" />
                <Skeleton variant="text" width="60%" />
                <Skeleton variant="text" width="70%" />
              </Stack>
            ) : loadError ? (
              <ErrorState title={loadError} onRetry={onRetry} />
            ) : (
              <>
                {visual}
                {rows.length > 0 && (
                  <Box
                    component="dl"
                    sx={{
                      m: 0,
                      display: "grid",
                      gridTemplateColumns: "max-content 1fr",
                      columnGap: 2,
                      rowGap: 1.5,
                    }}
                  >
                    {rows.map((row) => (
                      <React.Fragment key={row.label}>
                        <Typography
                          component="dt"
                          variant="s1"
                          color="text.secondary"
                        >
                          {row.label}
                        </Typography>
                        <Typography
                          component="dd"
                          variant="s1"
                          color="text.primary"
                          sx={{
                            m: 0,
                            wordBreak: "break-word",
                            fontVariantNumeric: "tabular-nums",
                          }}
                        >
                          {row.value}
                        </Typography>
                      </React.Fragment>
                    ))}
                  </Box>
                )}
                {children}
              </>
            )}
            {notice && <Alert severity="warning">{notice}</Alert>}
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          {extraAction}
          {footNote && (
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{ mr: "auto", fontVariantNumeric: "tabular-nums" }}
            >
              {footNote}
            </Typography>
          )}
          <Button
            size="small"
            variant="outlined"
            disabled={busy}
            onClick={onClose}
          >
            Cancel
          </Button>
          {confirmTip ? (
            <Tooltip title={confirmTip} arrow describeChild>
              <span>{confirm}</span>
            </Tooltip>
          ) : (
            confirm
          )}
        </Stack>
      </Stack>
    </SideDrawer>
  );
}

ConfirmStepDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string,
  projectId: PropTypes.string.isRequired,
  sample: PropTypes.object,
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      label: PropTypes.string.isRequired,
      value: PropTypes.node.isRequired,
    }),
  ),
  visual: PropTypes.node,
  children: PropTypes.node,
  loading: PropTypes.bool,
  loadError: PropTypes.string,
  onRetry: PropTypes.func,
  notice: PropTypes.string,
  error: PropTypes.string,
  busy: PropTypes.bool,
  confirmLabel: PropTypes.string.isRequired,
  confirmTip: PropTypes.string,
  confirmDisabled: PropTypes.bool,
  onConfirm: PropTypes.func.isRequired,
  footNote: PropTypes.node,
  extraAction: PropTypes.node,
};
