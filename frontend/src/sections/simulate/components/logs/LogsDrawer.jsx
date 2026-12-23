import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import LogViewer from "./LogViewer";

/**
 * @typedef {object} LogsDrawerProps
 * @property {boolean} [open]
 * @property {() => void} [onClose]
 * @property {object | null} [log]
 * @property {string} [title]
 * @property {string} [subtitle]
 * @property {string} [backLabel]
 * @property {string | null} [focusLineId]
 * @property {boolean} [loading]
 * @property {Error | object | string | null} [error]
 * @property {string | null} [emptyText]
 * @property {((log?: object) => void) | null} [onDownload]
 * @property {(() => void) | null} [onLoadMore]
 * @property {boolean} [loadingMore]
 * @property {(() => void) | null} [onRetry]
 * @property {boolean} [retrying]
 */

/**
 * A sandbox's full log in a side drawer (960 wide).
 *
 * @param {LogsDrawerProps} props
 */
export default function LogsDrawer({
  open,
  onClose,
  log,
  title,
  subtitle,
  backLabel = "Back",
  focusLineId,
  loading = false,
  error = null,
  emptyText = null,
  onDownload = null,
  onLoadMore = null,
  loadingMore = false,
  onRetry = null,
  retrying = false,
}) {
  if (!open) return null;

  return (
    <SideDrawer open={open} onClose={onClose} width={960} hideClose>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          data-testid="logs-drawer-header"
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <IconButton
            size="small"
            onClick={onClose}
            aria-label={backLabel}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          >
            <Iconify icon="solar:alt-arrow-left-linear" width={16} />
          </IconButton>
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m3", fontWeight: 600 }}>
              {title || log?.title || "Logs"}
            </Typography>
            {subtitle && (
              <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
                {subtitle}
              </Typography>
            )}
          </Box>
          <IconButton
            size="small"
            onClick={onClose}
            aria-label="Close logs"
            sx={{ color: "text.secondary", flexShrink: 0 }}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
          <LogViewer
            log={log}
            focusLineId={focusLineId}
            loading={loading}
            error={error}
            emptyText={emptyText}
            onDownload={onDownload}
            onLoadMore={onLoadMore}
            loadingMore={loadingMore}
            onRetry={onRetry}
            retrying={retrying}
          />
        </Box>
      </Stack>
    </SideDrawer>
  );
}

LogsDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  log: PropTypes.object,
  title: PropTypes.string,
  subtitle: PropTypes.string,
  backLabel: PropTypes.string,
  focusLineId: PropTypes.string,
  loading: PropTypes.bool,
  error: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  emptyText: PropTypes.string,
  onDownload: PropTypes.func,
  onLoadMore: PropTypes.func,
  loadingMore: PropTypes.bool,
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
};
