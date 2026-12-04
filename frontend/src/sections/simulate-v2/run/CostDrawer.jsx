import PropTypes from "prop-types";
import { Box, IconButton, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../components/SideDrawer";
import CostTab from "./CostTab";

/*
  The run's exact cost, opened from the cost line in the run header (or an
  old ?tab=cost link): metered components, pending usage, final or
  provisional, and every adjustment. The same metering Insights' cost
  answers read.
*/
export default function CostDrawer({ open, onClose, runLabel, ...costProps }) {
  return (
    <SideDrawer open={open} onClose={onClose} width={{ xs: "100%", md: 880 }}>
      <Box sx={{ height: "100%", display: "flex", flexDirection: "column" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{
            px: 2.5,
            py: 1.75,
            borderBottom: 1,
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            noWrap
            sx={{ typography: "m3", fontWeight: 600, flex: 1, minWidth: 0 }}
          >
            {`Cost · ${runLabel}`}
          </Typography>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify icon="solar:close-linear" width={20} />
          </IconButton>
        </Stack>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2.5 }}>
          <CostTab {...costProps} />
        </Box>
      </Box>
    </SideDrawer>
  );
}
CostDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
  runLabel: PropTypes.string,
};
