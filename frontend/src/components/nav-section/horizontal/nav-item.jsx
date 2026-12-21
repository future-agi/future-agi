import React from "react";
import PropTypes from "prop-types";
import { forwardRef } from "react";

import Box from "@mui/material/Box";
import Link from "@mui/material/Link";
import Tooltip from "@mui/material/Tooltip";
import { alpha, styled } from "@mui/material/styles";
import ListItemButton from "@mui/material/ListItemButton";
import CustomTooltip from "src/components/tooltip";

import { RouterLink } from "src/routes/components";

import Iconify from "../../iconify";

// ----------------------------------------------------------------------

// Match vertical navigation: the anchor owns keyboard focus, not its visual row.
const NAV_LINK_FOCUS = {
  outline: "none",
  "&:focus-visible": {
    outline: (theme) => `2px solid ${theme.palette.primary.main}`,
    outlineOffset: "-2px",
  },
};

// eslint-disable-next-line react/display-name
const NavItem = forwardRef(
  (
    {
      title,
      path,
      icon,
      info,
      disabled,
      disabledTooltip,
      caption,
      tooltip,
      roles,
      //
      open,
      depth,
      active,
      "aria-current": ariaCurrent,
      hasChild,
      externalLink,
      currentRole = "admin",
      ...other
    },
    ref,
  ) => {
    const subItem = depth !== 1;

    // `tooltip`: what the item opens, on hover only (no caption line). It
    // describes the link, which keeps its title as its name.
    const withTooltip = (link) =>
      tooltip ? (
        <CustomTooltip
          show
          describeChild
          title={tooltip}
          placement="bottom"
          arrow
        >
          {link}
        </CustomTooltip>
      ) : (
        link
      );

    const renderContent = (
      <StyledNavItem
        ref={ref}
        open={open}
        depth={depth}
        active={active}
        disabled={disabled}
        {...other}
        {...(!disabled && { tabIndex: -1, role: "presentation" })}
      >
        {icon && (
          <Box component="span" className="icon">
            {icon}
          </Box>
        )}

        {title && (
          <Box component="span" className="label">
            {title}
          </Box>
        )}

        {caption && (
          <Tooltip title={caption} arrow>
            <Iconify
              width={14}
              icon="solar:info-circle-linear"
              className="caption"
            />
          </Tooltip>
        )}

        {info && (
          <Box component="span" className="info">
            {info}
          </Box>
        )}

        {hasChild && (
          <Iconify
            width={14}
            className="arrow"
            icon={
              subItem
                ? "solar:alt-arrow-right-linear"
                : "solar:alt-arrow-down-linear"
            }
          />
        )}
      </StyledNavItem>
    );

    // Hidden item by role
    if (roles && !roles.includes(`${currentRole}`)) {
      return null;
    }

    if (disabled) {
      return (
        <CustomTooltip
          title={disabledTooltip || title}
          show={!!disabledTooltip}
          placement="bottom"
          arrow
        >
          {renderContent}
        </CustomTooltip>
      );
    }

    if (externalLink)
      return (
        <Link
          href={path}
          target="_blank"
          rel="noopener"
          color="inherit"
          underline="none"
          sx={{
            ...NAV_LINK_FOCUS,
            ...(disabled && {
              cursor: "default",
            }),
          }}
        >
          {renderContent}
        </Link>
      );

    return withTooltip(
      <Link
        component={RouterLink}
        href={path}
        aria-current={ariaCurrent || (active ? "page" : undefined)}
        color="inherit"
        underline="none"
        sx={{
          ...NAV_LINK_FOCUS,
          ...(disabled && {
            cursor: "default",
          }),
        }}
      >
        {renderContent}
      </Link>,
    );
  },
);

NavItem.propTypes = {
  "aria-current": PropTypes.string,
  open: PropTypes.bool,
  active: PropTypes.bool,
  path: PropTypes.string,
  depth: PropTypes.number,
  icon: PropTypes.element,
  info: PropTypes.element,
  title: PropTypes.string,
  disabled: PropTypes.bool,
  disabledTooltip: PropTypes.string,
  hasChild: PropTypes.bool,
  caption: PropTypes.string,
  tooltip: PropTypes.string,
  externalLink: PropTypes.bool,
  currentRole: PropTypes.string,
  roles: PropTypes.arrayOf(PropTypes.string),
};

export default NavItem;

// ----------------------------------------------------------------------

const StyledNavItem = styled(ListItemButton, {
  shouldForwardProp: (prop) => prop !== "active",
})(({ active, open, depth, theme }) => {
  const subItem = depth !== 1;

  const opened = open && !active;

  const baseStyles = {
    item: {
      ...theme.typography.body2,
      borderRadius: 6,
      color: theme.palette.text.secondary,
      fontWeight: theme.typography.fontWeightMedium,
    },
    icon: {
      width: 22,
      height: 22,
      flexShrink: 0,
      marginRight: theme.spacing(1),
    },
    label: {
      textTransform: "capitalize",
    },
    caption: {
      marginLeft: theme.spacing(0.75),
      color: theme.palette.text.disabled,
    },
    info: {
      display: "inline-flex",
      marginLeft: theme.spacing(0.75),
    },
    arrow: {
      marginLeft: theme.spacing(0.75),
    },
  };

  return {
    // Root item
    ...(!subItem && {
      ...baseStyles.item,
      minHeight: 32,
      flexShrink: 0,
      padding: theme.spacing(0, 0.75),
      "& .icon": {
        ...baseStyles.icon,
      },
      "& .label": {
        ...baseStyles.label,
        whiteSpace: "nowrap",
      },
      "& .caption": {
        ...baseStyles.caption,
      },
      "& .info": {
        ...baseStyles.info,
      },
      "& .arrow": {
        ...baseStyles.arrow,
      },
      ...(active && {
        color: theme.palette.primary.dark,
        backgroundColor: alpha(theme.palette.primary.main, 0.12),
        fontWeight: theme.typography.fontWeightSemiBold,
      }),
      ...(opened && {
        color: theme.palette.text.primary,
        backgroundColor: theme.palette.action.hover,
      }),
    }),

    // Sub item
    ...(subItem && {
      ...baseStyles.item,
      minHeight: 34,
      padding: theme.spacing(0, 1),
      "& .icon": {
        ...baseStyles.icon,
      },
      "& .label": {
        ...baseStyles.label,
        flexGrow: 1,
      },
      "& .caption": {
        ...baseStyles.caption,
      },
      "& .info": {
        ...baseStyles.info,
      },
      "& .arrow": {
        ...baseStyles.arrow,
        marginRight: theme.spacing(-0.5),
      },
      ...(active && {
        color: theme.palette.primary.dark,
        backgroundColor: alpha(theme.palette.primary.main, 0.12),
        fontWeight: theme.typography.fontWeightSemiBold,
      }),
      ...(opened && {
        color: theme.palette.text.primary,
        backgroundColor: theme.palette.action.hover,
      }),
    }),
  };
});
