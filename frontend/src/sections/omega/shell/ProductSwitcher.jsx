import React, { useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import ButtonBase from "@mui/material/ButtonBase";
import Menu from "@mui/material/Menu";
import MenuItem from "@mui/material/MenuItem";
import Tooltip from "@mui/material/Tooltip";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { alpha } from "@mui/material/styles";
import { useNavigate } from "react-router";

import { useAuthContext } from "src/auth/hooks";
import Logo from "src/components/logo";
import { usePathname } from "src/routes/hooks";
import { GatewayIcon } from "src/sections/gateway/shell/gateway-icons";

import { InboxCount, TriggerDot } from "./ConsoleSwitcherParts";
import { inboxLabel, useConsoleInbox } from "./console-inbox";
import { OmegaIcon } from "./icons";
import {
  isConsoleClosed,
  useConsoleAccess,
  VIEWER_SWITCHER_DETAIL,
} from "./omega-access";
import {
  PRODUCT,
  PRODUCTS,
  isConsolePath,
  pathForProduct,
  productForPath,
  writeLastProduct,
} from "./products";
import { OMEGA_PRODUCT, PRODUCT_STATUS } from "./rollout";
import { useOmegaProducts } from "./useOmegaProducts";

// The Future AGI top-left mark, turned into a product switcher:
// Future AGI | AI Gateway | Omega Console. The Omega Console is listed only
// when VITE_OMEGA_CONSOLE=1 and the rollout admits it; the AI Gateway is
// always listed. The current product comes from the route.
// The "Omega Console" entry also carries the Console's Inbox count (CP P15)
// and, for a viewer, "Ask an admin for access" (CP P10).

function ProductMark({ productId, size = 20 }) {
  if (productId === PRODUCT.OMEGA_CONSOLE) {
    return (
      <OmegaIcon name="console" size={size} sx={{ color: "primary.main" }} />
    );
  }
  if (productId === PRODUCT.AI_GATEWAY) {
    return (
      <GatewayIcon name="gateway" size={size} sx={{ color: "primary.main" }} />
    );
  }
  return (
    <Logo
      disabledLink
      width={size}
      height={size}
      sx={{ width: size, height: size, alignItems: "center" }}
    />
  );
}

ProductMark.propTypes = {
  productId: PropTypes.string.isRequired,
  size: PropTypes.number,
};

function ProductName({ productId }) {
  return (
    <Typography
      component="span"
      sx={{
        fontSize: 14,
        lineHeight: "22px",
        fontWeight: 600,
        color: "text.primary",
        whiteSpace: "nowrap",
        // A long name gives way before the chevron leaves the pill.
        minWidth: 0,
        overflow: "hidden",
        textOverflow: "ellipsis",
      }}
    >
      {PRODUCTS.find((product) => product.id === productId)?.label}
    </Typography>
  );
}

ProductName.propTypes = { productId: PropTypes.string.isRequired };

function ProductTile({ productId }) {
  return (
    <Box
      sx={(theme) => ({
        width: 28,
        height: 28,
        borderRadius: "6px",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        flexShrink: 0,
        border: `1px solid ${
          theme.palette.mode === "dark"
            ? theme.palette.divider
            : theme.palette.border.strong
        }`,
        backgroundColor:
          productId === PRODUCT.FUTURE_AGI
            ? theme.palette.background.paper
            : alpha(theme.palette.primary.main, 0.08),
      })}
    >
      <ProductMark productId={productId} size={16} />
    </Box>
  );
}

ProductTile.propTypes = { productId: PropTypes.string.isRequired };

// With the Console not admitted for this workspace (READINESS 3.13) there is
// nothing to switch to: the plain Future AGI mark, no menu and no Console
// entry. Collapsed, the mark alone: the mini rail's head starts with this row.
function StaticBrand({ collapsed, sx }) {
  if (collapsed) {
    return (
      <Box
        data-testid="omega-product-brand"
        sx={{
          width: 36,
          height: 36,
          display: "inline-flex",
          alignItems: "center",
          justifyContent: "center",
          ...sx,
        }}
      >
        <ProductMark productId={PRODUCT.FUTURE_AGI} />
      </Box>
    );
  }
  return (
    <Box
      data-testid="omega-product-brand"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: "6px",
        ml: "8px",
        my: "4px",
        px: "4px",
        py: "4px",
        ...sx,
      }}
    >
      <ProductMark productId={PRODUCT.FUTURE_AGI} />
      <ProductName productId={PRODUCT.FUTURE_AGI} />
    </Box>
  );
}

StaticBrand.propTypes = { collapsed: PropTypes.bool, sx: PropTypes.object };

export default function ProductSwitcher({
  collapsed = false,
  fullWidthMenu = false,
  sx,
}) {
  const navigate = useNavigate();
  const { user } = useAuthContext() || {};
  // Below 640px every product menu is full width minus the gutters, whichever
  // bar or drawer head opened it (SHELL-CONTRACT-1122 section 5).
  const narrow = useMediaQuery("(max-width:639.95px)");
  const menuFullWidth = fullWidthMenu || (narrow && !collapsed);
  const pathname = usePathname();
  const anchorRef = useRef(null);
  const [open, setOpen] = useState(false);
  const [openedBy, setOpenedBy] = useState("mouse");
  const menuId = useId();
  const omegaProducts = useOmegaProducts();
  const consoleStatus = omegaProducts.statusOf(OMEGA_PRODUCT.CONSOLE);
  const productHere = productForPath(pathname);
  // Not admitted, the Console does not run at its address: a page of Future
  // AGI stands there and says why (ProductGate).
  const current =
    productHere === PRODUCT.OMEGA_CONSOLE &&
    consoleStatus !== PRODUCT_STATUS.ADMITTED
      ? PRODUCT.FUTURE_AGI
      : productHere;
  const currentLabel = PRODUCTS.find((p) => p.id === current)?.label;
  // Fail closed: list Omega Console only when /api/capabilities/ admits it
  // (admitted or paused), matching ProductGate on /dashboard/console/*.
  const options = PRODUCTS.filter(
    (product) =>
      product.id !== PRODUCT.OMEGA_CONSOLE ||
      omegaProducts.listed(OMEGA_PRODUCT.CONSOLE),
  );
  // The Console's count only with the Console on offer for this workspace
  // (READINESS 3.13). The menu holds the products and nothing else: one
  // "Products" label, no notifications block (SHELL-CONTRACT-1122 section 2).
  const consoleOffered = options.some((p) => p.id === PRODUCT.OMEGA_CONSOLE);
  const { access } = useConsoleAccess();
  const viewer = isConsoleClosed(access);
  const inbox = useConsoleInbox();
  // Elsewhere in Future AGI the trigger says when the Console has approvals
  // waiting; on the Console page the Console's own sidebar shows them.
  const waiting =
    current !== PRODUCT.OMEGA_CONSOLE && !viewer && consoleOffered
      ? inboxLabel(inbox)
      : null;
  const triggerLabel = `Switch product (current: ${currentLabel})${
    waiting ? `, ${waiting} in Omega Console` : ""
  }`;
  const describe = (product) =>
    product.id === PRODUCT.OMEGA_CONSOLE && viewer
      ? VIEWER_SWITCHER_DETAIL
      : product.description;

  if (options.length < 2 && current === PRODUCT.FUTURE_AGI) {
    return <StaticBrand collapsed={collapsed} sx={sx} />;
  }

  const choose = (productId) => {
    setOpen(false);
    // A blocked Console route shows the Future AGI label at a Console URL.
    const leavingConsole =
      productId === PRODUCT.FUTURE_AGI && isConsolePath(pathname);
    if (productId === current && !leavingConsole) return;
    // Persist Future AGI and AI Gateway immediately on switcher selection.
    // Omega Console is persisted only by OmegaConsoleLayout once the frame is
    // actually connected for an admitted, allowed user.
    if (
      productId === PRODUCT.FUTURE_AGI ||
      productId === PRODUCT.AI_GATEWAY
    ) {
      writeLastProduct(user?.id, productId);
    }
    navigate(pathForProduct(productId, user?.id));
  };

  const trigger = collapsed ? (
    <Tooltip title={`${currentLabel} · Switch product`} placement="right">
      <ButtonBase
        disableRipple
        ref={anchorRef}
        onClick={() => setOpen(true)}
        aria-label={triggerLabel}
        aria-haspopup="menu"
        aria-expanded={open ? "true" : "false"}
        aria-controls={open ? menuId : undefined}
        data-testid="omega-product-switcher"
        sx={{
          // Only the Console's waiting dot needs a positioned trigger; with no
          // Console on offer the trigger is exactly the AI Gateway line's.
          ...(waiting ? { position: "relative" } : {}),
          width: 36,
          height: 36,
          borderRadius: "6px",
          "@media (hover: hover)": {
            "&:hover": { backgroundColor: "action.hover" },
          },
          ...sx,
        }}
      >
        <ProductMark productId={current} size={20} />
        <TriggerDot inbox={waiting ? inbox : null} />
      </ButtonBase>
    </Tooltip>
  ) : (
    <ButtonBase
      disableRipple
      ref={anchorRef}
      onClick={(event) => {
        // A keyboard "click" has no pointer: detail is 0.
        setOpenedBy(event.detail === 0 ? "keyboard" : "mouse");
        setOpen(true);
      }}
      aria-label={triggerLabel}
      aria-haspopup="menu"
      aria-expanded={open ? "true" : "false"}
      aria-controls={open ? menuId : undefined}
      data-testid="omega-product-switcher"
      sx={(theme) => ({
        ...(waiting ? { position: "relative" } : {}),
        display: "inline-flex",
        alignItems: "center",
        gap: "4px",
        minWidth: 0,
        // Fills the brand row up to the collapse toggle.
        flex: 1,
        ml: "8px",
        height: 32,
        px: "4px",
        borderRadius: "6px",
        // At rest the pill reads as a control: a hairline border.
        border: `1px solid ${
          theme.palette.mode === "dark"
            ? theme.palette.divider
            : theme.palette.border.strong
        }`,
        justifyContent: "flex-start",
        minHeight: "32px",
        // Touch devices have no hover: a hover band there reads as stuck.
        "@media (hover: hover)": {
          // The theme's hover (5% white) barely shows in dark: 10% there.
          "&:hover": {
            backgroundColor:
              theme.palette.mode === "dark"
                ? alpha(theme.palette.common.white, 0.1)
                : theme.palette.action.hover,
          },
        },
        // Inside the narrow drawer, the same inset the nav items have.
        [theme.breakpoints.down("md")]: { ml: "12px", mt: "8px" },
        // Pressed and open fill the whole pill, one step darker than hover.
        // A brand tint in light, white in dark; the wordmark darkens to
        // primary.dark on it so it keeps 4.5:1 (primary on its own tint is 3.9).
        "&:active, &[aria-expanded='true']": {
          backgroundColor:
            theme.palette.mode === "dark"
              ? alpha(theme.palette.common.white, 0.16)
              : alpha(theme.palette.primary.main, 0.12),
        },
        "&:active [data-wordmark], &[aria-expanded='true'] [data-wordmark]": {
          color: theme.palette.primary.dark,
        },
        "&.Mui-focusVisible": {
          outline: (theme) => `2px solid ${theme.palette.primary.main}`,
          outlineOffset: 1,
        },
        ...sx,
      })}
    >
      <ProductMark productId={current} />
      <ProductName productId={current} />
      <OmegaIcon
        name="chevronDown"
        size={20}
        sx={{
          color: "text.primary",
          flexShrink: 0,
          // The chevron sits at the pill's right edge, like the workspace row.
          ml: "auto",
          transition: "transform 150ms ease",
          transform: open ? "rotate(180deg)" : "none",
          "@media (prefers-reduced-motion: reduce)": { transition: "none" },
        }}
      />
      <TriggerDot inbox={waiting ? inbox : null} />
    </ButtonBase>
  );

  return (
    <>
      {trigger}
      <Menu
        id={menuId}
        open={open}
        anchorEl={
          (!collapsed &&
            anchorRef.current?.closest(
              '[data-testid="omega-nav-brand-row"]',
            )) ||
          anchorRef.current
        }
        onClose={() => setOpen(false)}
        // The default 16 px threshold would push the menu out of the drawer's
        // 8 px gutter; the menu's own margin supplies it. A full-width phone
        // menu keeps the 16 px gutters.
        marginThreshold={menuFullWidth ? 16 : 0}
        anchorOrigin={{
          vertical: collapsed ? "top" : "bottom",
          horizontal: collapsed ? "right" : "left",
        }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        MenuListProps={{ "aria-label": "Products", dense: true }}
        slotProps={{
          paper: {
            sx: (theme) => ({
              // An opaque surface of its own, the theme's overlay with paper
              // as the fallback (as theme/css.js paper()), so the sidebar
              // never shows through the open menu in light or dark.
              backgroundColor:
                theme.palette.background.overlay ||
                theme.palette.background.paper,
              backgroundImage: "none",
              borderRadius: "8px",
              border: "1px solid",
              borderColor: "divider",
              // No boxShadow here: the Menu's paper is an overlay, so it takes
              // the theme's dropdown shadow (MuiPopover paper override).
              mt: collapsed ? 0 : 0.5,
              ml: menuFullWidth ? 0 : 1,
              width: menuFullWidth ? "calc(100vw - 32px)" : 264,
              maxWidth: "calc(100vw - 32px)",
              // The narrow drawer is 200 px wide: the menu fits inside its
              // 8 px gutters, below the brand row, never over the logo.
              // Below 640px the menu is full width instead (above).
              ...(menuFullWidth
                ? {}
                : {
                    [theme.breakpoints.down("md")]: {
                      width: collapsed ? 264 : 184,
                      maxWidth: "calc(100vw - 48px)",
                    },
                  }),
              p: "4px",
            }),
          },
        }}
      >
        <Typography
          component="li"
          aria-hidden
          sx={{
            display: "block",
            px: 2,
            pt: 0.75,
            pb: 0.5,
            fontSize: "11px",
            fontWeight: 500,
            // text.secondary, not text.disabled: 11 px text needs 4.5:1 in
            // both themes (axe color-contrast, CP A11Y1). Sentence case, as
            // the DS asks of every label.
            color: "text.secondary",
          }}
        >
          Products
        </Typography>
        {options.map((product) => {
          const selected = product.id === current;
          return (
            <MenuItem
              key={product.id}
              selected={selected}
              onClick={() => choose(product.id)}
              data-testid={`omega-product-option-${product.id}`}
              data-input={openedBy}
              sx={{
                px: 1,
                py: 0.75,
                gap: 1.25,
                borderRadius: "6px",
                alignItems: "center",
                // Selection is the fill and the check; the outline is
                // keyboard focus only, drawn inside the row so it never clips.
                outline: "none",
                "&.Mui-selected, &.Mui-selected:hover": {
                  backgroundColor: "action.selected",
                },
                "&.Mui-focusVisible": {
                  outline: (theme) => `2px solid ${theme.palette.primary.main}`,
                  outlineOffset: -2,
                },
                // Opened with the mouse: the selected row is fill and check
                // only, the outline is for keyboard users.
                "&[data-input='mouse'].Mui-focusVisible": { outline: "none" },
              }}
            >
              <ProductTile productId={product.id} />
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography
                  fontSize={13}
                  lineHeight="18px"
                  fontWeight={500}
                  color="text.primary"
                  noWrap
                >
                  {product.label}
                </Typography>
                <Typography
                  fontSize={11}
                  lineHeight="14px"
                  color="text.secondary"
                  data-testid={`omega-product-detail-${product.id}`}
                  sx={{
                    // Two lines, then an ellipsis: never cut mid-sentence at 390.
                    display: "-webkit-box",
                    WebkitBoxOrient: "vertical",
                    WebkitLineClamp: 2,
                    overflow: "hidden",
                    whiteSpace: "normal",
                  }}
                >
                  {describe(product)}
                </Typography>
              </Box>
              {product.id === PRODUCT.OMEGA_CONSOLE && !viewer && (
                <InboxCount inbox={inbox} />
              )}
              {selected && (
                <OmegaIcon
                  name="check"
                  size={16}
                  sx={{ color: "primary.main" }}
                  aria-label="Current product"
                />
              )}
            </MenuItem>
          );
        })}
      </Menu>
    </>
  );
}

ProductSwitcher.propTypes = {
  collapsed: PropTypes.bool,
  fullWidthMenu: PropTypes.bool,
  sx: PropTypes.object,
};
