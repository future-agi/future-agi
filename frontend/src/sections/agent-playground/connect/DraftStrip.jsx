import PropTypes from "prop-types";
import {
  Box,
  Button,
  Collapse,
  IconButton,
  LinearProgress,
  Skeleton,
  Stack,
  Typography,
  useMediaQuery,
} from "@mui/material";
import { TransitionGroup } from "react-transition-group";
import Iconify from "src/components/iconify";
import { scanOpen, useAgentScan } from "src/api/agents/agentConnect";

const FAILED = ["failed", "error"];

/**
 * One kept draft: its name, how its scan is going, Open and a discard ×.
 * "Read" only shows once the scan has finished, not when it starts.
 */
export function DraftRow({
  icon,
  name,
  details = "",
  scanId = null,
  doneLabel = "",
  idleLabel = "",
  onOpen,
  onDiscard,
  discardLabel,
  disabled = false,
  testId = "draft-row",
}) {
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const scan = useAgentScan(scanId);
  const failed =
    !!scanId && (scan.isError || FAILED.includes(scan.data?.status));
  // Until the first poll lands the scan's state is unknown: a bar, not "Finding agents".
  const loading = !!scanId && !failed && !scan.data;
  const running = !!scanId && !failed && !loading && scanOpen(scan.data);
  const status = loading
    ? ""
    : failed
      ? "Couldn't find the agents"
      : running
        ? "Finding agents"
        : scanId
          ? doneLabel
          : idleLabel;
  return (
    <Box data-testid={testId}>
      <Stack direction="row" alignItems="center" spacing={1.25}>
        <Iconify
          icon={icon}
          width={20}
          sx={{ color: "text.secondary", flexShrink: 0 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
            {name}
          </Typography>
          {(loading || status || details) && (
            <Typography
              noWrap
              sx={{ typography: "s3", color: "text.secondary" }}
            >
              {loading && (
                <Skeleton
                  data-testid="draft-status-loading"
                  component="span"
                  width={110}
                  sx={{
                    display: "inline-block",
                    verticalAlign: "middle",
                    bgcolor: "divider",
                  }}
                />
              )}
              {status && (
                <Box
                  component="span"
                  sx={failed ? { color: "status.danger.fg" } : undefined}
                >
                  {status}
                </Box>
              )}
              {(loading || status) && details ? " · " : ""}
              {details}
            </Typography>
          )}
        </Box>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={disabled}
          onClick={onOpen}
          sx={{ flexShrink: 0 }}
        >
          Open
        </Button>
        <IconButton
          size="small"
          aria-label={discardLabel}
          disabled={disabled}
          onClick={onDiscard}
        >
          <Iconify icon="solar:close-linear" width={16} />
        </IconButton>
      </Stack>
      <Collapse in={running} timeout={reduce ? 0 : "auto"} unmountOnExit>
        <LinearProgress sx={{ mt: 1.25 }} />
      </Collapse>
    </Box>
  );
}

DraftRow.propTypes = {
  icon: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  details: PropTypes.string,
  scanId: PropTypes.string,
  doneLabel: PropTypes.string,
  idleLabel: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
  onDiscard: PropTypes.func.isRequired,
  discardLabel: PropTypes.string.isRequired,
  disabled: PropTypes.bool,
  testId: PropTypes.string,
};

/**
 * "Continue where you left off": the drafts a closed drawer kept, one row
 * each. Discarding only forgets the draft in this tab; a scan keeps running.
 */
export default function DraftStrip({ rows, disabled = false, sx }) {
  const reduce = useMediaQuery("(prefers-reduced-motion: reduce)");
  const timeout = reduce ? 0 : "auto";
  return (
    <Collapse in={rows.length > 0} timeout={timeout} unmountOnExit>
      <Box data-testid="draft-strip" sx={sx}>
        <Typography
          sx={{ typography: "s2", fontWeight: 500, color: "text.secondary" }}
        >
          Continue where you left off
        </Typography>
        <TransitionGroup>
          {rows.map(({ key, ...row }) => (
            <Collapse key={key} timeout={timeout}>
              <Box
                sx={{
                  mt: 1,
                  px: 2,
                  py: 1.25,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <DraftRow {...row} disabled={disabled} />
              </Box>
            </Collapse>
          ))}
        </TransitionGroup>
      </Box>
    </Collapse>
  );
}

DraftStrip.propTypes = {
  rows: PropTypes.arrayOf(PropTypes.shape({ key: PropTypes.string.isRequired }))
    .isRequired,
  disabled: PropTypes.bool,
  sx: PropTypes.object,
};
