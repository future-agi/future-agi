import { Box, Drawer } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import PersonaInfo from "./PersonaInfo";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";

const PersonaInfoDrawer = ({ open, onClose, persona, onUseInEnvironment }) => {
  const covered = useDrawerCovered(open);
  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      sx={coveredDrawerSx(covered)}
    >
      <Box sx={{ width: 640, height: "100vh" }}>
        <PersonaInfo
          persona={persona}
          onClose={onClose}
          onUseInEnvironment={onUseInEnvironment}
        />
      </Box>
    </Drawer>
  );
};

PersonaInfoDrawer.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  // Still passed by PersonaView / PersonaListView; the drawer is read-only.
  editPersona: PropTypes.object,
  setSelectedTab: PropTypes.func,
  persona: PropTypes.object,
  onUseInEnvironment: PropTypes.func,
};

export default PersonaInfoDrawer;
