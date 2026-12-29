import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { ThemeProvider, useTheme } from "@mui/material/styles";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "src/utils/insights-telemetry";

// MUI renders Modals (Popover, Menu, Select, Dialog, Drawer) and Poppers
// (Tooltip, Autocomplete) into document.body, outside the Insights page root
// that carries the Replay block attribute. Inside this scope each of them
// gets the same attribute as a default prop, so Replay records its portal as
// an empty box too. A Drawer gets it on its own root as well, so a persistent
// drawer that a Portal moves to document.body is blocked the same way.
function withBlockedPortals(outer) {
  const components = outer.components ?? {};
  const blocked = (name) => ({
    ...components[name],
    defaultProps: {
      ...components[name]?.defaultProps,
      ...INSIGHTS_REPLAY_BLOCK_PROPS,
    },
  });
  return {
    ...outer,
    components: {
      ...components,
      MuiDrawer: blocked("MuiDrawer"),
      MuiModal: blocked("MuiModal"),
      MuiPopper: blocked("MuiPopper"),
    },
  };
}

export default function InsightsReplayScope({ children }) {
  const outer = useTheme();
  const theme = useMemo(() => withBlockedPortals(outer), [outer]);
  return <ThemeProvider theme={theme}>{children}</ThemeProvider>;
}

InsightsReplayScope.propTypes = {
  children: PropTypes.node,
};
