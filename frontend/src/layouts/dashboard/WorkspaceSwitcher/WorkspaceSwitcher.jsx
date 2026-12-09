import {
  Box,
  Popover,
  Typography,
  Button,
  ButtonBase,
  Avatar,
  Divider,
  Tooltip,
  useMediaQuery,
} from "@mui/material";
import React, { useEffect, useId, useRef, useState } from "react";
import SVGColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import SelectWorkspace from "./SelectWorkspace";
import SelectOrganization from "./SelectOrganization";
import {
  NARROW_SWITCHER_QUERY,
  ROW_HEIGHT,
  RoleText,
  formatRole,
  rowHeightSx,
  rowTextSx,
  touchTargetSx,
} from "./SwitcherList";
import { ORG_CREATE_SSO_REASON, canInviteMembers } from "./orgCreateReason";
import CreateOrganizationModal from "./CreateOrganizationModal";
import ThemeSelector from "./ThemeSelector";
import {
  useSettingsOpen,
  useCreateWorkspaceModal,
  useCreateOrganizationModal,
} from "../states";
import { useAuthContext } from "src/auth/hooks";
import { signOutToSignIn } from "src/auth/sign-out";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useOrganization } from "src/contexts/OrganizationContext";
import PropTypes from "prop-types";
import { ConfirmDialog } from "src/components/custom-dialog";
import { useLocation, useNavigate } from "react-router";
import AllActionForm from "src/pages/dashboard/settings/UserManagementV2/AllActionForm";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { isPrototypeMode } from "src/utils/prototype";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { useOrganizationSettingsLanding } from "src/pages/dashboard/settings/organization-settings-landing";
import { takeWorkspaceSwitchFocus } from "./switchFocus";

// --- Section header with optional + button -----------------------------------

const SectionHeader = ({ label, onAdd, disabledReason }) => (
  <Box
    sx={{
      display: "flex",
      alignItems: "center",
      justifyContent: "space-between",
      px: 1.5,
      pt: 1,
      pb: 0.5,
    }}
  >
    {/* Sentence-case section label, like the sidebar's group labels. */}
    <Typography
      sx={{
        fontSize: 12,
        lineHeight: "16px",
        fontWeight: 500,
        textTransform: "none",
        letterSpacing: 0,
        color: "text.tertiary",
      }}
    >
      {label}
    </Typography>
    {onAdd && (
      // Never removed (owner rule): when creation is not allowed the + stays,
      // disabled, and says why.
      <Tooltip
        title={disabledReason || ""}
        disableHoverListener={!disabledReason}
      >
        <Box
          component={ButtonBase}
          // Tab still reaches it; the arrow keys walk the rows themselves.
          data-arrow-skip="true"
          aria-label={
            disabledReason
              ? `Create ${label.toLowerCase()}. ${disabledReason}`
              : `Create ${label.toLowerCase()}`
          }
          aria-disabled={disabledReason ? "true" : undefined}
          onClick={(e) => {
            e.stopPropagation();
            if (!disabledReason) onAdd();
          }}
          sx={{
            cursor: disabledReason ? "default" : "pointer",
            display: "flex",
            alignItems: "center",
            borderRadius: "4px",
            p: 0.25,
            ...touchTargetSx,
            opacity: disabledReason ? 0.5 : 1,
            "&:hover": {
              backgroundColor: disabledReason ? "transparent" : "action.hover",
            },
          }}
        >
          <Iconify
            icon="solar:add-linear"
            sx={{ width: 16, height: 16, color: "text.disabled" }}
          />
        </Box>
      </Tooltip>
    )}
  </Box>
);

SectionHeader.propTypes = {
  label: PropTypes.string.isRequired,
  onAdd: PropTypes.func,
  disabledReason: PropTypes.string,
};

// --- Clickable menu row -------------------------------------------------------

const MenuRow = ({
  icon,
  title,
  onClick,
  onPointerEnter,
  onPointerLeave,
  hasSubmenu,
  active,
}) => (
  <Box
    component={ButtonBase}
    aria-expanded={hasSubmenu ? active : undefined}
    onClick={onClick}
    onKeyDown={(event) => {
      if (hasSubmenu && event.key === "ArrowRight") {
        event.preventDefault();
        onClick?.(event);
      }
    }}
    onPointerEnter={onPointerEnter}
    onPointerLeave={onPointerLeave}
    sx={{
      display: "flex",
      alignItems: "center",
      gap: 1,
      px: 1.5,
      ...rowHeightSx,
      cursor: "pointer",
      borderRadius: "6px",
      mx: 0.5,
      width: "calc(100% - 8px)",
      textAlign: "left",
      "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main" },
      backgroundColor: active ? "action.selected" : "transparent",
      "&:hover": { backgroundColor: "action.hover" },
    }}
  >
    {icon}
    <Typography sx={{ ...rowTextSx, flex: 1 }}>{title}</Typography>
    {hasSubmenu && (
      <Iconify
        icon="solar:alt-arrow-right-linear"
        sx={{ width: 16, height: 16, color: "text.secondary" }}
      />
    )}
  </Box>
);

MenuRow.propTypes = {
  icon: PropTypes.node,
  title: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  onPointerEnter: PropTypes.func,
  onPointerLeave: PropTypes.func,
  hasSubmenu: PropTypes.bool,
  active: PropTypes.bool,
};

// --- Listed row that opens nothing for this person ---------------------------

// Stays in the menu and in the tab order, named by its title, and says why it
// opens nothing; a click or a key press does nothing.
const UnavailableMenuRow = ({ icon, title, reason }) => {
  const titleId = useId();
  const reasonId = useId();
  return (
    <Box
      component={ButtonBase}
      disableRipple
      aria-disabled="true"
      aria-labelledby={titleId}
      aria-describedby={reasonId}
      sx={{
        display: "flex",
        alignItems: "flex-start",
        gap: 1,
        px: 1.5,
        py: 0.5,
        minHeight: ROW_HEIGHT,
        [`@media ${NARROW_SWITCHER_QUERY}`]: { minHeight: 44 },
        cursor: "default",
        borderRadius: "6px",
        mx: 0.5,
        width: "calc(100% - 8px)",
        textAlign: "left",
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "primary.main",
        },
      }}
    >
      {icon}
      <Box component="span" sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          id={titleId}
          component="span"
          display="block"
          color="text.disabled"
          sx={rowTextSx}
        >
          {title}
        </Typography>
        <Typography
          id={reasonId}
          component="span"
          display="block"
          variant="caption"
          color="text.secondary"
        >
          {reason}
        </Typography>
      </Box>
    </Box>
  );
};

UnavailableMenuRow.propTypes = {
  icon: PropTypes.node,
  title: PropTypes.string.isRequired,
  reason: PropTypes.string.isRequired,
};

// --- Avatar row (workspace / org current) ------------------------------------

const AvatarRow = React.forwardRef(
  (
    {
      letter,
      label,
      roleLabel,
      onPointerEnter,
      onPointerLeave,
      onClick,
      active,
    },
    ref,
  ) => {
    const roleId = useId();
    return (
      <Box
        component={ButtonBase}
        ref={ref}
        aria-label={label}
        aria-describedby={roleLabel ? roleId : undefined}
        aria-expanded={active}
        onKeyDown={(event) => {
          if (event.key === "ArrowRight") {
            event.preventDefault();
            onClick?.(event);
          }
        }}
        onPointerEnter={onPointerEnter}
        onPointerLeave={onPointerLeave}
        onClick={onClick}
        sx={{
          display: "flex",
          alignItems: "center",
          gap: 1,
          px: 1.5,
          ...rowHeightSx,
          cursor: "pointer",
          borderRadius: "6px",
          mx: 0.5,
          width: "calc(100% - 8px)",
          textAlign: "left",
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "primary.main",
          },
          backgroundColor: active ? "action.selected" : "transparent",
          "&:hover": { backgroundColor: "action.hover" },
        }}
      >
        <Avatar
          variant="rounded"
          sx={{
            width: 20,
            height: 20,
            borderRadius: "4px",
            fontSize: "12px",
            fontWeight: 600,
          }}
        >
          {letter}
        </Avatar>
        <Typography
          sx={{
            ...rowTextSx,
            flex: 1,
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
          title={label}
        >
          {label}
        </Typography>
        <RoleText id={roleId}>{roleLabel}</RoleText>
        <Iconify
          icon="solar:alt-arrow-right-linear"
          sx={{ width: 16, height: 16, color: "text.secondary" }}
        />
      </Box>
    );
  },
);

AvatarRow.displayName = "AvatarRow";
AvatarRow.propTypes = {
  active: PropTypes.bool,
  letter: PropTypes.string,
  label: PropTypes.string,
  roleLabel: PropTypes.string,
  onPointerEnter: PropTypes.func,
  onPointerLeave: PropTypes.func,
  onClick: PropTypes.func,
  color: PropTypes.string,
};

// --- Main component ----------------------------------------------------------

const WorkspaceSwitcher = ({ collapsed }) => {
  const [open, setOpen] = useState(false);
  const [focusSubmenu, setFocusSubmenu] = useState(null);
  const [wsPopperOpen, setWsPopperOpen] = useState(false);
  const [wsPopperAnchorEl, setWsPopperAnchorEl] = useState(null);
  const [orgPopperOpen, setOrgPopperOpen] = useState(false);
  const [orgPopperAnchorEl, setOrgPopperAnchorEl] = useState(null);
  const [themePopperOpen, setThemePopperOpen] = useState(false);
  const [themePopperAnchorEl, setThemePopperAnchorEl] = useState(null);
  const [deleteModalOpen, setDeleteModalOpen] = useState(false);
  const [inviteUser, setInviteUser] = useState(false);
  const anchorEl = useRef(null);
  const triggerRef = useRef(null);
  const pressPointerType = useRef(null);
  const wsPopperTimeoutRef = useRef(null);
  const orgPopperTimeoutRef = useRef(null);
  const themePopperTimeoutRef = useRef(null);

  const navigate = useNavigate();
  const location = useLocation();
  const { logout, user } = useAuthContext();
  const {
    currentWorkspaceId,
    currentWorkspaceDisplayName,
    currentWorkspaceRole,
  } = useWorkspace();
  const {
    currentOrganizationDisplayName,
    currentOrganizationName,
    currentOrganizationRole,
  } = useOrganization();
  // "Organization settings" opens where it leads somewhere this person may
  // open: on cloud (Usage Summary, open to every role), and off cloud only
  // when an organization settings page admits their role. Until the
  // deployment mode is known, it stays offered as before. Everyone else still
  // sees the row, disabled, with the reason.
  const { isCloud, isSuccess: deploymentModeKnown } = useDeploymentMode();
  const organizationSettingsPage = useOrganizationSettingsLanding();
  const offerOrganizationSettings =
    isPrototypeMode() ||
    !deploymentModeKnown ||
    isCloud ||
    organizationSettingsPage !== null;

  const wsRoleLabel = formatRole(currentWorkspaceRole);
  const orgRoleLabel = formatRole(currentOrganizationRole);
  // Below 640px the menu takes the full width minus the 16px gutters.
  const narrow = useMediaQuery(NARROW_SWITCHER_QUERY);

  const orgDisplayLabel =
    currentOrganizationDisplayName || currentOrganizationName || "Organization";

  const wsDisplayLabel =
    currentWorkspaceDisplayName ||
    user?.default_workspace_display_name ||
    "Workspace";

  const canCreateOrganization = user?.can_create_organization === true;
  const canInvite = canInviteMembers({
    currentWorkspaceRole,
    user,
    currentOrganizationRole,
  });

  const onLogoutClick = () => {
    trackEvent(Events.logoutConfirmed, { [PropertyName.click]: "click" });
    signOutToSignIn(logout, navigate);
  };

  const clearPopperTimeouts = () => {
    [wsPopperTimeoutRef, orgPopperTimeoutRef, themePopperTimeoutRef].forEach(
      (ref) => {
        clearTimeout(ref.current);
        ref.current = null;
      },
    );
  };

  // Explicit activation focuses choices; hover keeps the existing preview.
  const openSubmenu = (name, target, focus = null) => {
    clearPopperTimeouts();
    setFocusSubmenu(focus);
    setWsPopperOpen(name === "workspace");
    setOrgPopperOpen(name === "organization");
    setThemePopperOpen(name === "theme");
    if (name === "workspace") setWsPopperAnchorEl(target);
    if (name === "organization") setOrgPopperAnchorEl(target);
    if (name === "theme") setThemePopperAnchorEl(target);
  };

  // Close all sub-poppers
  const closeAllPoppers = () => {
    clearPopperTimeouts();
    setFocusSubmenu(null);
    setWsPopperOpen(false);
    setOrgPopperOpen(false);
    setThemePopperOpen(false);
  };

  const submenuTriggerProps = (name, active, setActive, timeoutRef) => ({
    active,
    onClick: (event) => {
      // Some browsers still dispatch click as a MouseEvent. The preceding
      // pointerdown distinguishes a tap from a mouse or keyboard click.
      const byTouch =
        event.type === "click" &&
        (event.nativeEvent.pointerType === "touch" ||
          (!event.nativeEvent.pointerType &&
            event.detail > 0 &&
            pressPointerType.current === "touch"));
      pressPointerType.current = null;
      const target = event.currentTarget;
      if (byTouch && active && focusSubmenu?.name === name) {
        target.focus();
        closeAllPoppers();
      } else {
        openSubmenu(name, target, { name, byTouch, target });
      }
    },
    onPointerEnter: (event) => {
      if (event.pointerType === "mouse") openSubmenu(name, event.currentTarget);
    },
    onPointerLeave: (event) => {
      if (event.pointerType !== "mouse") return;
      timeoutRef.current = setTimeout(() => setActive(false), 100);
    },
  });

  // A workspace switch reloads the page; focus comes back to this trigger,
  // where the person started, instead of the page body.
  useEffect(() => {
    if (takeWorkspaceSwitchFocus()) triggerRef.current?.focus();
  }, []);

  // Cleanup timeouts on unmount
  useEffect(() => {
    return () => {
      if (wsPopperTimeoutRef.current) clearTimeout(wsPopperTimeoutRef.current);
      if (orgPopperTimeoutRef.current)
        clearTimeout(orgPopperTimeoutRef.current);
      if (themePopperTimeoutRef.current)
        clearTimeout(themePopperTimeoutRef.current);
    };
  }, []);

  // Arrow keys, Home and End move between the open menu's own rows. Keys that
  // a submenu or its search box handled (or that start inside them) are left
  // alone, so ArrowLeft/ArrowRight/Escape keep their submenu meaning.
  const moveBetweenRows = (event) => {
    if (event.defaultPrevented) return;
    if (!["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
    if (event.target.closest?.('[role="group"], input, textarea')) return;
    const rows = Array.from(
      event.currentTarget.querySelectorAll("button:not(:disabled)"),
    ).filter((row) => !row.closest('[role="group"]') && !row.dataset.arrowSkip);
    if (!rows.length) return;
    event.preventDefault();
    const index = rows.indexOf(document.activeElement);
    let next;
    if (event.key === "Home") next = 0;
    else if (event.key === "End") next = rows.length - 1;
    else if (event.key === "ArrowDown") next = (index + 1) % rows.length;
    else
      next =
        index < 0 ? rows.length - 1 : (index - 1 + rows.length) % rows.length;
    rows[next].focus();
  };

  return (
    <Box sx={{ px: 0.5, width: collapsed ? "48px" : "auto" }}>
      {/* ---- Trigger button ---- */}
      <Box
        // A keyboard user reaches and opens the switcher like a button.
        ref={triggerRef}
        role="button"
        tabIndex={0}
        aria-label="Switch workspace"
        aria-haspopup="dialog"
        aria-expanded={open}
        sx={{
          cursor: "pointer",
          borderRadius: "6px",
          width: "100%",
          outline: "none",
          "&:hover": { backgroundColor: "action.hover" },
          "&:focus-visible": {
            outline: (theme) => `2px solid ${theme.palette.primary.main}`,
            outlineOffset: "-2px",
          },
        }}
        onClick={() => setOpen(!open)}
        data-testid="workspace-switcher"
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            setOpen(!open);
          }
        }}
      >
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            borderRadius: "6px",
            px: 0.75,
            height: ROW_HEIGHT,
            ...touchTargetSx,
            width: "100%",
            justifyContent: collapsed ? "center" : "space-between",
          }}
          ref={anchorEl}
        >
          <Avatar
            variant="rounded"
            sx={{
              width: 20,
              height: 20,
              borderRadius: "4px",
            }}
          >
            <Typography fontSize={11} fontWeight={600} color="text.primary">
              {wsDisplayLabel?.slice(0, 1)}
            </Typography>
          </Avatar>

          {!collapsed && (
            <Typography
              fontSize={13}
              lineHeight="20px"
              color="text.primary"
              sx={{
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                flex: 1,
              }}
              fontWeight={500}
            >
              {wsDisplayLabel}
            </Typography>
          )}
          {!collapsed && (
            <SVGColor
              src="/assets/icons/custom/lucide--chevron-down.svg"
              sx={{ width: "16px", height: "16px" }}
            />
          )}
        </Box>
      </Box>

      {/* ---- Popover dropdown ---- */}
      <Popover
        open={open}
        onClose={() => {
          setOpen(false);
          closeAllPoppers();
        }}
        anchorEl={anchorEl.current}
        anchorOrigin={{ vertical: 26, horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            role: "dialog",
            "aria-label": "Workspace and account",
            sx: {
              overflow: "visible",
              borderRadius: "8px",
              mt: 0.5,
              width: narrow ? "calc(100vw - 32px)" : 240,
              py: 0.5,
            },
            onKeyDown: moveBetweenRows,
            onPointerDownCapture: (event) => {
              pressPointerType.current = event.pointerType;
            },
            onClickCapture: (event) => {
              // Tapping non-focusable space in the parent menu won't always
              // move focus, so handle this dismissal separately from blur.
              if (
                focusSubmenu?.byTouch &&
                !focusSubmenu.target.contains(event.target) &&
                !event.target.closest?.('[role="group"]')
              )
                closeAllPoppers();
            },
          },
        }}
      >
        {/* ============ WORKSPACE section ============ */}
        <SectionHeader
          label="Workspace"
          // L7b absent-sweep (switcher:org-workspace-actions): creating a
          // workspace or an organization and inviting members are not
          // mocked, so prototype builds leave them out.
          onAdd={
            !isPrototypeMode() &&
            user?.ws_enabled &&
            (user?.organization_role === "Owner" ||
              user?.organization_role === "Admin")
              ? () => {
                  setOpen(false);
                  useCreateWorkspaceModal.getState().setOpen(true);
                  trackEvent(Events.workspaceCreateClicked, {
                    [PropertyName.click]: "click",
                  });
                }
              : undefined
          }
        />

        {/* Current workspace with sub-menu */}
        {user?.ws_enabled && (
          <AvatarRow
            letter={wsDisplayLabel?.slice(0, 1)}
            label={wsDisplayLabel}
            roleLabel={wsRoleLabel}
            {...submenuTriggerProps(
              "workspace",
              wsPopperOpen,
              setWsPopperOpen,
              wsPopperTimeoutRef,
            )}
          />
        )}

        {/* Invite members */}
        {canInvite && !isPrototypeMode() && (
          <MenuRow
            icon={
              <Iconify
                icon="solar:add-linear"
                sx={{ width: 16, height: 16, color: "text.secondary" }}
              />
            }
            title="Invite members"
            onClick={() => {
              trackEvent(Events.workspaceInviteMembersClicked, {
                [PropertyName.click]: "click",
              });
              setInviteUser(true);
              setOpen(false);
            }}
          />
        )}

        {/* Settings */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:settings-linear"
              sx={{ width: 16, height: 16, color: "text.secondary" }}
            />
          }
          title="Workspace settings"
          onClick={() => {
            useSettingsOpen.setState({ settingOpen: true });
            trackEvent(Events.workspaceSettingsClicked, {
              [PropertyName.click]: "click",
            });
            localStorage.setItem(
              "redirect-url-from-settings",
              location.pathname,
            );
            navigate(
              currentWorkspaceId
                ? `/dashboard/settings/workspace/${currentWorkspaceId}/general`
                : "/dashboard/settings/profile-settings",
            );
            setOpen(false);
            closeAllPoppers(); // Close sub-poppers to prevent hover triggering during navigation
          }}
        />

        <Divider sx={{ my: 0.5 }} />

        {/* ============ ORGANIZATION section ============ */}
        <SectionHeader
          label="Organization"
          onAdd={
            isPrototypeMode()
              ? undefined
              : () => {
                  setOpen(false);
                  useCreateOrganizationModal.getState().setOpen(true);
                }
          }
          disabledReason={
            canCreateOrganization ? undefined : ORG_CREATE_SSO_REASON
          }
        />

        {/* Current organization with sub-menu */}
        <AvatarRow
          letter={orgDisplayLabel?.slice(0, 1)}
          label={orgDisplayLabel}
          roleLabel={orgRoleLabel}
          // eslint-disable-next-line no-restricted-syntax -- ds: avatar (organisation)
          color="#b8a068"
          {...submenuTriggerProps(
            "organization",
            orgPopperOpen,
            setOrgPopperOpen,
            orgPopperTimeoutRef,
          )}
        />

        {/* Organization settings */}
        {offerOrganizationSettings ? (
          <MenuRow
            icon={
              <Iconify
                icon="solar:settings-linear"
                sx={{ width: 16, height: 16, color: "text.secondary" }}
              />
            }
            title="Organization settings"
            onClick={() => {
              localStorage.setItem(
                "redirect-url-from-settings",
                location.pathname,
              );
              // L7b absent-sweep: a prototype build has no usage summary (not
              // mocked); its Organization settings open the Workspaces page.
              // Elsewhere an organization Owner or Admin opens Org Settings:
              // the settings menu lists it for them and its route admits them.
              // Everyone else opens the usage summary route, which lands on
              // the organization page their role opens where it is not offered.
              const orgRole = user?.organization_role;
              let destination = "/dashboard/settings/usage-summary";
              if (isPrototypeMode()) {
                destination = "/dashboard/settings/workspace";
              } else if (orgRole === "Owner" || orgRole === "Admin") {
                destination = "/dashboard/settings/org-settings";
              }
              navigate(destination);
              setOpen(false);
              closeAllPoppers(); // Close sub-poppers to prevent hover triggering during navigation
            }}
          />
        ) : (
          <UnavailableMenuRow
            icon={
              <Iconify
                icon="solar:settings-linear"
                sx={{ width: 16, height: 16, color: "text.disabled" }}
              />
            }
            title="Organization settings"
            reason="No organization settings page is open to your role."
          />
        )}

        <Divider sx={{ my: 0.5 }} />

        {/* ============ ACCOUNT section ============ */}
        <SectionHeader label="Account" />

        {/* User info */}
        <Box
          component={ButtonBase}
          onPointerEnter={(event) => {
            if (event.pointerType === "mouse") closeAllPoppers();
          }}
          onClick={() => {
            setOpen(false);
            closeAllPoppers();
            navigate("/dashboard/settings/profile-settings");
          }}
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            px: 1.5,
            py: 0.5,
            minHeight: ROW_HEIGHT,
            [`@media ${NARROW_SWITCHER_QUERY}`]: { minHeight: 44 },
            mx: 0.5,
            width: "calc(100% - 8px)",
            textAlign: "left",
            "&:focus-visible": {
              outline: "2px solid",
              outlineColor: "primary.main",
            },
            cursor: "pointer",
            borderRadius: "6px",
            "&:hover": { backgroundColor: "action.hover" },
          }}
        >
          <Avatar
            sx={{
              width: 24,
              height: 24,
              fontSize: "12px",
              fontWeight: 600,
            }}
          >
            {(user?.name || user?.email || "U")?.slice(0, 1).toUpperCase()}
          </Avatar>
          <Box sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              fontWeight={500}
              color="text.primary"
              typography="s2_1"
              sx={{
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
              title={user?.name || "User"}
            >
              {user?.name || "User"}
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                display: "block",
              }}
              title={user?.email}
            >
              {user?.email}
            </Typography>
          </Box>
        </Box>

        {/* Theme */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:monitor-linear"
              sx={{ width: 16, height: 16, color: "text.secondary" }}
            />
          }
          title="Theme"
          hasSubmenu
          {...submenuTriggerProps(
            "theme",
            themePopperOpen,
            setThemePopperOpen,
            themePopperTimeoutRef,
          )}
        />

        {/* Log out */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:logout-linear"
              sx={{ width: 16, height: 16, color: "text.secondary" }}
            />
          }
          title="Log out"
          onClick={() => {
            trackEvent(Events.logoutClicked, {
              [PropertyName.click]: "click",
            });
            setDeleteModalOpen(true);
            setOpen(false);
          }}
        />
        {/* Inside the popover so keyboard focus remains in its focus trap. */}
        <SelectWorkspace
          open={open && wsPopperOpen}
          anchorEl={wsPopperAnchorEl}
          setOpen={setWsPopperOpen}
          autoFocus={focusSubmenu?.name === "workspace"}
          openedByTouch={
            focusSubmenu?.name === "workspace" && focusSubmenu.byTouch
          }
          ref={wsPopperTimeoutRef}
        />
        <SelectOrganization
          open={open && orgPopperOpen}
          anchorEl={orgPopperAnchorEl}
          setOpen={setOrgPopperOpen}
          canCreateOrganization={canCreateOrganization}
          autoFocus={focusSubmenu?.name === "organization"}
          openedByTouch={
            focusSubmenu?.name === "organization" && focusSubmenu.byTouch
          }
          ref={orgPopperTimeoutRef}
        />
        <ThemeSelector
          open={open && themePopperOpen}
          anchorEl={themePopperAnchorEl}
          setOpen={setThemePopperOpen}
          autoFocus={focusSubmenu?.name === "theme"}
          openedByTouch={focusSubmenu?.name === "theme" && focusSubmenu.byTouch}
          ref={themePopperTimeoutRef}
        />
      </Popover>

      {/* ---- Modals ---- */}
      <ConfirmDialog
        open={deleteModalOpen}
        onClose={() => setDeleteModalOpen(false)}
        title="Log out?"
        content={
          <Typography color="text.secondary">
            You&apos;ll need to sign in again.
          </Typography>
        }
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={onLogoutClick}
          >
            Log out
          </Button>
        }
      />
      {!isPrototypeMode() && (
        <>
          <AllActionForm
            openActionForm={inviteUser ? { action: "invite-user" } : null}
            onClose={() => setInviteUser(false)}
            requiredKeys={{ email: true, role: true }}
            showInviteLinks
          />
          {canCreateOrganization && <CreateOrganizationModal />}
        </>
      )}
    </Box>
  );
};

WorkspaceSwitcher.propTypes = {
  collapsed: PropTypes.bool,
};

export default WorkspaceSwitcher;
