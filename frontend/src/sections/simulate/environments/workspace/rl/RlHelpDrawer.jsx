import PropTypes from "prop-types";
import { Box, Button, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state/ErrorState";
import SideDrawer from "../../components/SideDrawer";
import { RL_COPY, RL_HELP_COPY, rlErrorDetail } from "./rl.constants";

// A failed read with one Try again, as the RL training drawer shows it.
export function RlLoadError({ title, error = null, onRetry }) {
  return (
    <ErrorState
      title={title}
      detail={rlErrorDetail(error)}
      action={
        <Button
          variant="outlined"
          color="inherit"
          size="small"
          startIcon={<Iconify icon="solar:refresh-linear" width={16} />}
          onClick={onRetry}
        >
          {RL_COPY.retry}
        </Button>
      }
    />
  );
}
RlLoadError.propTypes = {
  title: PropTypes.string.isRequired,
  error: PropTypes.object,
  onRetry: PropTypes.func.isRequired,
};

// The frame the Training runs help drawers share: the RL training drawer's header,
// a scrolling body and an optional footer line.
export default function RlHelpDrawer({
  open,
  onClose,
  title,
  subtitle,
  footer = null,
  width = 640,
  children,
}) {
  return (
    <SideDrawer
      open={open}
      onClose={onClose}
      width={{ xs: "100%", md: width }}
      hideClose
    >
      <Stack
        role="dialog"
        aria-label={title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              component="h2"
              sx={{ typography: "m1", fontWeight: "fontWeightSemiBold" }}
            >
              {title}
            </Typography>
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
              {subtitle}
            </Typography>
          </Box>
          <IconButton
            size="small"
            onClick={onClose}
            aria-label={RL_HELP_COPY.close}
          >
            <Iconify icon="solar:close-linear" width={16} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2.5, py: 2 }}>
          {children}
        </Box>
        {footer && (
          <Box
            sx={{
              px: 2.5,
              py: 1.5,
              borderTop: 1,
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            {footer}
          </Box>
        )}
      </Stack>
    </SideDrawer>
  );
}
RlHelpDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  title: PropTypes.string.isRequired,
  subtitle: PropTypes.string.isRequired,
  footer: PropTypes.node,
  width: PropTypes.number,
  children: PropTypes.node,
};
