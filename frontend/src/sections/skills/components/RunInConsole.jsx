import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Button, ListItemIcon, MenuItem } from "@mui/material";

import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import { landingFlags } from "src/sections/omega/console/console-landing";
import {
  isConsoleClosed,
  useConsoleAccess,
} from "src/sections/omega/shell/omega-access";
import {
  OMEGA_PRODUCT,
  PRODUCT_STATUS,
} from "src/sections/omega/shell/rollout";
import { useOmegaConsole } from "src/sections/omega/shell/useOmegaConsole";
import { useOmegaProductStatus } from "src/sections/omega/shell/useOmegaProducts";

const LABEL = "Run in Omega Console";

// Omega runs here, and the operator says its Console opens a skill from a link.
const useOfferedHere = () => {
  const { enabled } = useOmegaConsole();
  return enabled && landingFlags().skills;
};

// Shown only to someone the Console opens for: the organization has it and the
// person's role may use it.
function ForConsoleUsers({ children }) {
  const status = useOmegaProductStatus(OMEGA_PRODUCT.CONSOLE);
  const { access } = useConsoleAccess();
  return status === PRODUCT_STATUS.ADMITTED && !isConsoleClosed(access)
    ? children
    : null;
}
ForConsoleUsers.propTypes = { children: PropTypes.node };

const skillShape = PropTypes.shape({
  id: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  latestVersion: PropTypes.number,
}).isRequired;

/** The skill page's button. A skill without a published version has none. */
export function RunInConsoleButton({ skill }) {
  const offered = useOfferedHere();
  if (!offered || !skill.latestVersion) return null;
  return (
    <ForConsoleUsers>
      <Button
        variant="outlined"
        color="primary"
        component={RouterLink}
        to={paths.dashboard.console.chatWithSkill(skill)}
      >
        {LABEL}
      </Button>
    </ForConsoleUsers>
  );
}
RunInConsoleButton.propTypes = { skill: skillShape };

/** The library row menu's item, off like Download until a version is published. */
export function RunInConsoleMenuItem({ skill, onClick }) {
  const offered = useOfferedHere();
  if (!offered) return null;
  return (
    <ForConsoleUsers>
      <MenuItem
        disabled={!skill.latestVersion}
        component={RouterLink}
        to={paths.dashboard.console.chatWithSkill(skill)}
        onClick={onClick}
      >
        <ListItemIcon>
          <Iconify icon="solar:play-linear" width={14} />
        </ListItemIcon>
        {LABEL}
      </MenuItem>
    </ForConsoleUsers>
  );
}
RunInConsoleMenuItem.propTypes = { skill: skillShape, onClick: PropTypes.func };
