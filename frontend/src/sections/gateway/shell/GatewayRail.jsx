import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Divider from "@mui/material/Divider";
import ListSubheader from "@mui/material/ListSubheader";
import Stack from "@mui/material/Stack";

import { usePathname } from "src/routes/hooks";
import NavItem from "src/components/nav-section/vertical/nav-item";
import MiniNavItem from "src/components/nav-section/mini/nav-item";

import useGatewayCommands from "../hooks/useGatewayCommands";
import { activeRailPath } from "./gateway-rail";
import { gatewayNavIcon } from "./gateway-icons";

// The AI Gateway's rail, drawn with the Future AGI nav's own items (NavItem
// styles the active state itself) and its group-header look, so it reads as
// the same sidebar. It marks one item active: the
// longest one the URL is under (the FA nav marks every prefix, which would
// keep Overview lit on every gateway page).
//
// Keep the FA nav's group spacing (label 8 px above, group 10 px below)
// without padding inside labels or after the final group (~711 px estimated).
// The existing scroller/overflow cue remains for smaller viewports; the fit
// spec pins spacing, not a desktop or phone browser measurement.

// The Future AGI nav's group label (nav-section-vertical): sentence-case
// 11px/500 in text.secondary on a 20 px row, no divider rule beside it.
function GroupHeader({ title }) {
  return (
    <ListSubheader
      disableGutters
      disableSticky
      component="div"
      sx={{
        display: "flex",
        alignItems: "center",
        mt: 1,
        p: 0,
        px: 1,
        mx: 0.5,
        height: 20,
        bgcolor: "transparent",
        fontSize: 11,
        lineHeight: "16px",
        fontWeight: 500,
        color: "text.secondary",
      }}
    >
      <Box
        component="span"
        sx={{
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {title}
      </Box>
    </ListSubheader>
  );
}

// A group whose only item has the group's own name ("Guardrails" over
// "Guardrails") shows the item alone: the label would only repeat it.
const headerShown = (group) =>
  Boolean(group.subheader) &&
  !(
    group.items.length === 1 &&
    group.items[0].title.toLowerCase() === group.subheader.toLowerCase()
  );

GroupHeader.propTypes = { title: PropTypes.string.isRequired };

// The rail takes the Future AGI nav's place under a pointer that has not
// moved, so the row that lands under it would read as hovered beside the
// current one. Rows show hover once the pointer moves over the rail; the
// current row keeps its own fill throughout.
const HOVER_AFTER_MOVE_SX = {
  '&[data-hover-ready="false"] .MuiListItemButton-root:not(.active):hover': {
    backgroundColor: "transparent",
  },
};

// The page a switched-off item opens is still its page: on it the item is
// the current link, not a disabled row, and the page says what is off.
function itemState(item, isActive) {
  if (isActive) return { disabled: false, caption: undefined };
  return { disabled: item.disabled, caption: item.caption };
}

export default function GatewayRail({ groups, collapsed = false }) {
  const pathname = usePathname();
  useGatewayCommands(groups);
  const active = useMemo(
    () =>
      activeRailPath(
        pathname,
        groups.flatMap((group) => group.items),
      ),
    [groups, pathname],
  );
  const [hoverReady, setHoverReady] = useState(false);
  const pointerProps = {
    "data-hover-ready": hoverReady ? "true" : "false",
    onMouseMove: hoverReady ? undefined : () => setHoverReady(true),
    sx: HOVER_AFTER_MOVE_SX,
  };

  if (collapsed) {
    return (
      <Stack
        component="nav"
        aria-label="AI Gateway"
        data-testid="gateway-rail"
        alignItems="center"
        gap="2px"
        {...pointerProps}
      >
        {groups.map((group, index) => (
          <React.Fragment key={group.id}>
            {index > 0 && (
              <Divider
                sx={{ width: 20, my: 0.5, borderColor: "action.hover" }}
              />
            )}
            {group.items.map((item) => {
              const isActive = item.path === active;
              const { disabled, caption } = itemState(item, isActive);
              return (
                <MiniNavItem
                  key={item.path}
                  title={item.title}
                  path={item.path}
                  icon={gatewayNavIcon(item.icon)}
                  depth={1}
                  disabled={disabled}
                  disabledTooltip={caption}
                  active={isActive}
                  className={isActive ? "active" : ""}
                  aria-current={isActive ? "page" : undefined}
                />
              );
            })}
          </React.Fragment>
        ))}
      </Stack>
    );
  }

  return (
    <Stack
      component="nav"
      aria-label="AI Gateway"
      data-testid="gateway-rail"
      {...pointerProps}
    >
      {groups.map((group, index) => (
        <Stack key={group.id} role="group" aria-label={group.subheader}>
          {headerShown(group) && <GroupHeader title={group.subheader} />}
          <Box
            sx={{
              px: 0.5,
              mb: index === groups.length - 1 ? 0 : "10px",
              width: "100%",
            }}
          >
            {group.items.map((item) => {
              const isActive = item.path === active;
              const { disabled, caption } = itemState(item, isActive);
              return (
                <NavItem
                  key={item.path}
                  title={
                    <Box
                      component="span"
                      sx={{
                        fontSize: "13px",
                        color: isActive ? "primary.main" : "text.secondary",
                        fontWeight: isActive ? 600 : 500,
                      }}
                    >
                      {item.title}
                    </Box>
                  }
                  path={item.path}
                  icon={gatewayNavIcon(item.icon)}
                  depth={1}
                  disabled={disabled}
                  caption={caption}
                  active={isActive}
                  className={isActive ? "active" : ""}
                  aria-current={isActive ? "page" : undefined}
                />
              );
            })}
          </Box>
        </Stack>
      ))}
    </Stack>
  );
}

GatewayRail.propTypes = {
  groups: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      subheader: PropTypes.string,
      items: PropTypes.arrayOf(
        PropTypes.shape({
          title: PropTypes.string.isRequired,
          path: PropTypes.string.isRequired,
          icon: PropTypes.string.isRequired,
          disabled: PropTypes.bool,
          caption: PropTypes.string,
        }),
      ).isRequired,
    }),
  ).isRequired,
  collapsed: PropTypes.bool,
};
