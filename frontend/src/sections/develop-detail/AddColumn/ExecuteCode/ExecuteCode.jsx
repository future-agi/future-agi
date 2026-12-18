import SideDrawer from "src/components/side-drawer";
import { Box, Button, IconButton, Typography } from "@mui/material";
import React, { useState } from "react";
import Iconify from "src/components/iconify";
import PropTypes from "prop-types";
import { useExecuteCodeStore } from "../../states";
import { CODE_COLUMNS_DISABLED_REASON } from "./codeDisabled";

const RIGHT_DRAWER_CONTENT_FITS_PHONE = {
  "& .MuiDrawer-paper": {
    maxWidth: { xs: "100vw", sm: "none" },
    borderLeftWidth: { xs: 0, sm: "1px" },
  },
};

// the capability contract: custom Python code is turned off. However this panel is opened
// (the column menu, the Add column picker, a Conditional Node branch, or the
// store set directly), it shows the reason and sends nothing: no config read,
// no Test preview, no create and no Update / re-run. The column's existing
// values stay readable in the grid.
export const ExecuteCodeChild = ({ onClose }) => (
  <Box
    data-testid="execute-code-disabled"
    sx={{
      padding: "20px",
      display: "flex",
      flexDirection: "column",
      gap: 2,
      // 550px; on a phone no wider than the screen, so the right-anchored
      // drawer keeps its title in view.
      width: "min(550px, 100vw)",
    }}
  >
    <Box
      sx={{
        display: "flex",
        justifyContent: "space-between",
        alignItems: "center",
      }}
    >
      <Typography fontWeight={600} color="text.secondary">
        Custom Python code
      </Typography>
      <IconButton aria-label="Close panel" onClick={onClose} size="small">
        <Iconify icon="solar:close-linear" />
      </IconButton>
    </Box>
    <Typography role="status" typography="s1" color="text.primary">
      {CODE_COLUMNS_DISABLED_REASON}
    </Typography>
    <Box>
      <Button variant="outlined" size="small" onClick={onClose}>
        Close
      </Button>
    </Box>
  </Box>
);

ExecuteCodeChild.propTypes = {
  onClose: PropTypes.func,
};

const ExecuteCode = () => {
  const { openExecuteCode, setOpenExecuteCode } = useExecuteCodeStore();

  const onClose = () => {
    setOpenExecuteCode(false);
  };

  const isOpen = Boolean(openExecuteCode);
  // Mount the drawer body only after the drawer is first opened, then keep it
  // mounted across close and reopen.
  const [hasOpened, setHasOpened] = useState(isOpen);
  if (isOpen && !hasOpened) setHasOpened(true);
  return (
    <SideDrawer
      size="md"
      open={Boolean(openExecuteCode)}
      // On a phone no wider than the screen and starting at its left edge.
      sx={RIGHT_DRAWER_CONTENT_FITS_PHONE}
      onClose={onClose}
      variant="persistent"
      PaperProps={{
        sx: {
          height: "100vh",
          position: "fixed",
          // Below md above the app's top bar, so the title and Close show.
          zIndex: (theme) => ({ xs: theme.zIndex.appBar + 2, md: 2 }),
          borderRadius: "8px",
          backgroundColor: "background.paper",
        },
      }}
      ModalProps={{
        BackdropProps: {
          style: { backgroundColor: "transparent" },
        },
      }}
    >
      {hasOpened && <ExecuteCodeChild onClose={onClose} />}
    </SideDrawer>
  );
};

export default ExecuteCode;
