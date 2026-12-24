import PropTypes from "prop-types";
import React from "react";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import PersonaInfo from "./PersonaInfo";

// The environment screens' shared drawer: transparent backdrop so the persona
// list stays readable, and the shell's own close ×.
const PersonaInfoDrawer = ({ open, onClose, persona, onUseInEnvironment }) => (
  <SideDrawer open={open} onClose={onClose} width={640}>
    <PersonaInfo persona={persona} onUseInEnvironment={onUseInEnvironment} />
  </SideDrawer>
);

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
