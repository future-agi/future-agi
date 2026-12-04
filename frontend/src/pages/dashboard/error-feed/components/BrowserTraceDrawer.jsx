import PropTypes from "prop-types";
import { Box, Drawer, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { coveredDrawerSx } from "src/hooks/use-drawer-stack";
import BrowserEvidence from "./BrowserEvidence";

/*
  One browser or computer-use trace from the Traces tab: the task, the page
  at the failing step, and every action the agent sent, in order.
*/

const MONO = "ui-monospace, SFMono-Regular, monospace";

export default function BrowserTraceDrawer({
  trace,
  covered,
  onClose,
  onPrev,
  onNext,
  hasPrev,
  hasNext,
}) {
  const reel = trace?.evidence?.fail_reel || [];
  const browser = trace?.evidence?.browser;
  return (
    <Drawer
      anchor="right"
      variant="persistent"
      open={!!trace}
      onClose={onClose}
      sx={coveredDrawerSx(covered)}
      PaperProps={{
        sx: {
          width: { xs: "100vw", md: 760 },
          height: "100vh",
          position: "fixed",
          right: 0,
          borderRadius: 0,
          bgcolor: "background.paper",
          display: "flex",
          flexDirection: "column",
          borderLeft: "1px solid",
          borderColor: "divider",
          transition: "none",
        },
      }}
      ModalProps={{
        BackdropProps: { style: { backgroundColor: "transparent" } },
      }}
    >
      {trace && browser && (
        <>
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            sx={{
              px: 2,
              py: 1,
              borderBottom: "1px solid",
              borderColor: "divider",
            }}
          >
            <Typography fontSize="13px" fontWeight={600} sx={{ flex: 1 }}>
              {trace.id}
            </Typography>
            <IconButton
              size="small"
              aria-label="Previous trace"
              disabled={!hasPrev}
              onClick={onPrev}
            >
              <Iconify icon="solar:alt-arrow-up-linear" width={14} />
            </IconButton>
            <IconButton
              size="small"
              aria-label="Next trace"
              disabled={!hasNext}
              onClick={onNext}
            >
              <Iconify icon="solar:alt-arrow-down-linear" width={14} />
            </IconButton>
            <IconButton size="small" aria-label="Close" onClick={onClose}>
              <Iconify icon="solar:close-circle-linear" width={16} />
            </IconButton>
          </Stack>
          <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2 }}>
            <Typography fontSize="13px" color="text.secondary" sx={{ mb: 1.5 }}>
              {trace.input}
            </Typography>
            <BrowserEvidence key={trace.id} browser={browser} />
            <Box
              sx={{
                mt: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: "8px",
                overflow: "hidden",
              }}
            >
              {reel.map((s, i) => (
                <Stack
                  key={i}
                  direction="row"
                  alignItems="baseline"
                  gap={1.25}
                  sx={{
                    px: 1.5,
                    py: 0.75,
                    borderTop: i ? "1px solid" : 0,
                    borderColor: "divider",
                  }}
                >
                  <Typography
                    fontSize="12px"
                    color="text.disabled"
                    sx={{ fontFamily: MONO, width: 20, flexShrink: 0 }}
                  >
                    {String(i).padStart(2, "0")}
                  </Typography>
                  <Typography
                    fontSize="12px"
                    fontWeight={600}
                    sx={{
                      width: 78,
                      flexShrink: 0,
                      color: s.isFailure
                        ? "status.danger.fg"
                        : "text.secondary",
                      fontFamily:
                        browser.control === "screen" ? MONO : "inherit",
                    }}
                  >
                    {s.label}
                  </Typography>
                  <Typography
                    fontSize="13px"
                    sx={{
                      flex: 1,
                      minWidth: 0,
                      color: s.isFailure ? "status.danger.fg" : "text.primary",
                    }}
                  >
                    {s.text}
                  </Typography>
                  {s.meta && (
                    <Typography
                      fontSize="12px"
                      color="text.disabled"
                      noWrap
                      sx={{ fontFamily: MONO, maxWidth: 220 }}
                    >
                      {s.meta}
                    </Typography>
                  )}
                </Stack>
              ))}
            </Box>
          </Box>
        </>
      )}
    </Drawer>
  );
}

BrowserTraceDrawer.propTypes = {
  trace: PropTypes.object,
  /* Hidden while a drawer opened after it is open (see TracesTab). */
  covered: PropTypes.bool,
  onClose: PropTypes.func,
  onPrev: PropTypes.func,
  onNext: PropTypes.func,
  hasPrev: PropTypes.bool,
  hasNext: PropTypes.bool,
};
