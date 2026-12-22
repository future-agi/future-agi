import React from "react";
import PropTypes from "prop-types";
import { ButtonBase, Typography } from "@mui/material";
import EnterpriseMark from "src/components/capability-gate/EnterpriseMark";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";

// The hover text: the tab's own `tooltip` (shown on the open tab too), with
// the lock before it and the shortcut after, which only the other tabs carry.
const hoverText = ({ tooltip, shortcut, isActive, locked }) =>
  [
    !isActive && locked && "Enterprise feature",
    tooltip,
    !isActive && shortcut && `Press ${shortcut}`,
  ]
    .filter(Boolean)
    .join(" · ");

// `locked`: the tab's feature isn't in this deployment's license or plan. It
// still opens, onto the upgrade gate; a lock says so.
// `isTabStop`: Tab lands on this tab although it isn't the open one, for a bar
// that has no open tab (a saved view that is gone or still loading).
const FixedTab = ({
  tabKey,
  label,
  icon,
  shortcut,
  tooltip,
  isActive,
  isTabStop = false,
  locked = false,
  onClick,
}) => (
  <CustomTooltip
    show={Boolean(hoverText({ tooltip, shortcut, isActive, locked }))}
    title={hoverText({ tooltip, shortcut, isActive, locked }) || label}
    // A `tooltip` describes the tab, so screen readers hear it too.
    describeChild={Boolean(tooltip)}
    placement="bottom"
    arrow
    size="small"
    type="black"
  >
    <ButtonBase
      role="tab"
      aria-selected={isActive}
      tabIndex={isActive || isTabStop ? 0 : -1}
      onClick={() => onClick(tabKey)}
      // The tooltip would otherwise become the tab's name ("Press 3").
      aria-label={locked ? `${label}, Enterprise feature` : label}
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 1,
        height: 26,
        px: "5px",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "4px",
        bgcolor: isActive ? "action.hover" : "background.paper",
        color: "text.primary",
        transition: "background-color 100ms",
        "&:hover": {
          bgcolor: isActive ? "action.selected" : "background.neutral",
        },
      }}
    >
      {icon && (
        <Iconify icon={icon} width={14} sx={{ color: "text.primary" }} />
      )}
      <Typography
        sx={{
          fontSize: 11,
          fontWeight: 500,
          fontFamily: "'IBM Plex Sans', sans-serif",
          color: "text.primary",
          whiteSpace: "nowrap",
          lineHeight: "18px",
        }}
      >
        {label}
      </Typography>
      {locked && <EnterpriseMark compact />}
    </ButtonBase>
  </CustomTooltip>
);

FixedTab.propTypes = {
  tabKey: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  icon: PropTypes.string,
  shortcut: PropTypes.string,
  tooltip: PropTypes.string,
  isActive: PropTypes.bool.isRequired,
  isTabStop: PropTypes.bool,
  locked: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

export default React.memo(FixedTab);
