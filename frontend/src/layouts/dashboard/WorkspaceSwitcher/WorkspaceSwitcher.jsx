import {
  Box,
  ButtonBase,
  Popover,
  Typography,
  Button,
  Avatar,
  Divider,
} from "@mui/material";
import React, { Suspense, useEffect, useRef, useState } from "react";
import SVGColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import SelectWorkspace from "./SelectWorkspace";
import SelectOrganization from "./SelectOrganization";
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
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import lazyWithRetry from "src/utils/lazyWithRetry";

// The invite dialog loads the first time it is opened.
const AllActionForm = lazyWithRetry(
  () => import("src/pages/dashboard/settings/UserManagementV2/AllActionForm"),
);

const focusVisibleSx = {
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "primary.main",
  },
};

// A button shrinks to its content, so the rows set their width: the menu's,
// less the 4px margin on each side.
const rowSx = {
  display: "flex",
  alignItems: "center",
  justifyContent: "flex-start",
  gap: 1,
  px: 1.5,
  py: 0.5,
  mx: 0.5,
  width: (theme) => `calc(100% - ${theme.spacing(1)})`,
  textAlign: "left",
  borderRadius: "6px",
  "&:hover": { backgroundColor: "action.hover" },
  ...focusVisibleSx,
};

// ArrowRight opens a row's submenu, as in a desktop menu.
const onArrowRight = (openSubmenu) => (event) => {
  if (event.key !== "ArrowRight") return;
  event.preventDefault();
  openSubmenu(event);
};

// MUI mounts a submenu one render after it opens, and a focus request made
// before that finds nothing to focus. This turns true one render later.
const useSubmenuAutoFocus = (open, pinned) => {
  const [autoFocus, setAutoFocus] = useState(false);
  useEffect(() => {
    setAutoFocus(open && pinned);
  }, [open, pinned]);
  return autoFocus;
};

// --- Section header with optional + button -----------------------------------

const SectionHeader = ({ label, onAdd, addLabel }) => (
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
        fontSize: 11,
        lineHeight: "14px",
        fontWeight: 500,
        textTransform: "none",
        letterSpacing: 0,
        color: "text.tertiary",
      }}
    >
      {label}
    </Typography>
    {onAdd && (
      <ButtonBase
        component="button"
        type="button"
        disableRipple
        aria-label={addLabel}
        onClick={(e) => {
          e.stopPropagation();
          onAdd();
        }}
        sx={{
          display: "flex",
          alignItems: "center",
          borderRadius: "4px",
          p: 0.25,
          "&:hover": { backgroundColor: "action.hover" },
          ...focusVisibleSx,
        }}
      >
        <Iconify
          icon="solar:add-linear"
          sx={{ width: 14, height: 14, color: "text.disabled" }}
        />
      </ButtonBase>
    )}
  </Box>
);

SectionHeader.propTypes = {
  label: PropTypes.string.isRequired,
  onAdd: PropTypes.func,
  addLabel: PropTypes.string,
};

// --- Clickable menu row -------------------------------------------------------

const MenuRow = ({
  icon,
  title,
  onClick,
  onMouseEnter,
  onMouseLeave,
  onKeyDown,
  hasSubmenu,
  expanded,
  active,
}) => (
  <ButtonBase
    component="button"
    type="button"
    disableRipple
    aria-expanded={hasSubmenu ? Boolean(expanded) : undefined}
    onClick={onClick}
    onMouseEnter={onMouseEnter}
    onMouseLeave={onMouseLeave}
    onKeyDown={onKeyDown}
    sx={{
      ...rowSx,
      backgroundColor: active ? "action.selected" : "transparent",
    }}
  >
    {icon}
    <Typography
      component="span"
      fontWeight={400}
      color="text.primary"
      typography="s2_1"
      sx={{ flex: 1 }}
    >
      {title}
    </Typography>
    {hasSubmenu && (
      <Iconify
        icon="solar:alt-arrow-right-linear"
        sx={{ width: 14, height: 14, color: "text.secondary" }}
      />
    )}
  </ButtonBase>
);

MenuRow.propTypes = {
  icon: PropTypes.node,
  title: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  onMouseEnter: PropTypes.func,
  onMouseLeave: PropTypes.func,
  onKeyDown: PropTypes.func,
  hasSubmenu: PropTypes.bool,
  expanded: PropTypes.bool,
  active: PropTypes.bool,
};

// --- Avatar row (workspace / org current) ------------------------------------

const AvatarRow = React.forwardRef(
  (
    { letter, label, expanded, onMouseEnter, onMouseLeave, onKeyDown, onClick },
    ref,
  ) => (
    <ButtonBase
      ref={ref}
      component="button"
      type="button"
      disableRipple
      aria-expanded={Boolean(expanded)}
      onMouseEnter={onMouseEnter}
      onMouseLeave={onMouseLeave}
      onKeyDown={onKeyDown}
      onClick={onClick}
      sx={rowSx}
    >
      <Avatar
        component="span"
        aria-hidden
        variant="rounded"
        sx={{
          width: 20,
          height: 20,
          borderRadius: "4px",
          fontSize: "11px",
          fontWeight: 600,
        }}
      >
        {letter}
      </Avatar>
      <Typography
        component="span"
        fontWeight={400}
        color="text.primary"
        typography="s2_1"
        sx={{
          flex: 1,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {label}
      </Typography>
      <Iconify
        icon="solar:alt-arrow-right-linear"
        sx={{ width: 14, height: 14, color: "text.secondary" }}
      />
    </ButtonBase>
  ),
);

AvatarRow.displayName = "AvatarRow";
AvatarRow.propTypes = {
  letter: PropTypes.string,
  label: PropTypes.string,
  expanded: PropTypes.bool,
  onMouseEnter: PropTypes.func,
  onMouseLeave: PropTypes.func,
  onKeyDown: PropTypes.func,
  onClick: PropTypes.func,
  color: PropTypes.string,
};

// --- Main component ----------------------------------------------------------

const WorkspaceSwitcher = ({ collapsed }) => {
  const [open, setOpen] = useState(false);
  const [wsPopperOpen, setWsPopperOpen] = useState(false);
  const [wsPopperAnchorEl, setWsPopperAnchorEl] = useState(null);
  const [orgPopperOpen, setOrgPopperOpen] = useState(false);
  const [orgPopperAnchorEl, setOrgPopperAnchorEl] = useState(null);
  const [themePopperOpen, setThemePopperOpen] = useState(false);
  const [themePopperAnchorEl, setThemePopperAnchorEl] = useState(null);
  // Opened by a click or a key, a submenu takes focus and stays open when the
  // pointer leaves. Opened by hover, it does neither.
  const [wsPinned, setWsPinned] = useState(false);
  const [orgPinned, setOrgPinned] = useState(false);
  const [themePinned, setThemePinned] = useState(false);
  const wsAutoFocus = useSubmenuAutoFocus(wsPopperOpen, wsPinned);
  const orgAutoFocus = useSubmenuAutoFocus(orgPopperOpen, orgPinned);
  const themeAutoFocus = useSubmenuAutoFocus(themePopperOpen, themePinned);
  const [deleteModalOpen, setDeleteModalOpen] = useState(false);
  const [inviteUser, setInviteUser] = useState(false);
  const [inviteFormMounted, setInviteFormMounted] = useState(false);
  const anchorEl = useRef(null);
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

  const orgDisplayLabel =
    currentOrganizationDisplayName || currentOrganizationName || "Organization";

  const wsDisplayLabel =
    currentWorkspaceDisplayName ||
    user?.default_workspace_display_name ||
    "Workspace";

  const allowedToInvite = ["Owner", "Admin", "workspace_admin"];
  const canInvite =
    allowedToInvite.includes(
      currentWorkspaceRole || user?.default_workspace_role,
    ) || allowedToInvite.includes(currentOrganizationRole);

  const onLogoutClick = () => {
    trackEvent(Events.logoutConfirmed, { [PropertyName.click]: "click" });
    signOutToSignIn(logout, navigate);
  };

  // Close all sub-poppers
  const closeAllPoppers = () => {
    setWsPopperOpen(false);
    setOrgPopperOpen(false);
    setThemePopperOpen(false);
  };

  const submenuOpen = wsPopperOpen || orgPopperOpen || themePopperOpen;
  const openSubmenuRow =
    (wsPopperOpen && wsPopperAnchorEl) ||
    (orgPopperOpen && orgPopperAnchorEl) ||
    (themePopperOpen && themePopperAnchorEl) ||
    null;

  // Hovering another row closes a pinned submenu. Give its focus back to its
  // own row first, so it is not lost with the submenu.
  const releasePinnedFocus = (nextRow) => {
    if (!(wsPinned || orgPinned || themePinned)) return;
    if (openSubmenuRow !== nextRow) openSubmenuRow?.focus();
  };

  const cancelClose = (timeoutRef) => {
    if (timeoutRef.current) {
      clearTimeout(timeoutRef.current);
      timeoutRef.current = null;
    }
  };

  const showWorkspaces = (row) => {
    cancelClose(wsPopperTimeoutRef);
    setWsPopperAnchorEl(row);
    setWsPopperOpen(true);
    setOrgPopperOpen(false);
    setThemePopperOpen(false);
  };
  const pinWorkspaces = (e) => {
    showWorkspaces(e.currentTarget);
    setWsPinned(true);
  };

  const showOrganizations = (row) => {
    cancelClose(orgPopperTimeoutRef);
    setOrgPopperAnchorEl(row);
    setOrgPopperOpen(true);
    setWsPopperOpen(false);
    setThemePopperOpen(false);
  };
  const pinOrganizations = (e) => {
    showOrganizations(e.currentTarget);
    setOrgPinned(true);
  };

  const showThemes = (row) => {
    cancelClose(themePopperTimeoutRef);
    setThemePopperAnchorEl(row);
    setThemePopperOpen(true);
    setWsPopperOpen(false);
    setOrgPopperOpen(false);
  };
  const pinThemes = (e) => {
    showThemes(e.currentTarget);
    setThemePinned(true);
  };

  // The submenus render outside the menu, and its focus trap is off while one
  // is open. Tab past either end goes back to the submenu's row, not to the
  // page behind the menu. The submenu closes when it loses focus.
  const onSubmenuKeyDown = (e) => {
    if (e.key !== "Tab") return;
    const panel = e.target.closest('[role="group"]');
    const stops = Array.from(
      panel?.querySelectorAll("input, button:not(:disabled)") || [],
    );
    const index = stops.indexOf(e.target);
    const staysInside = e.shiftKey ? index > 0 : index < stops.length - 1;
    if (staysInside) return;
    e.preventDefault();
    openSubmenuRow?.focus();
  };

  useEffect(() => {
    if (!wsPopperOpen) setWsPinned(false);
  }, [wsPopperOpen]);

  useEffect(() => {
    if (!orgPopperOpen) setOrgPinned(false);
  }, [orgPopperOpen]);

  useEffect(() => {
    if (!themePopperOpen) setThemePinned(false);
  }, [themePopperOpen]);

  // Every way the menu closes takes its submenus with it, a pinned one too.
  useEffect(() => {
    if (open) return;
    setWsPopperOpen(false);
    setOrgPopperOpen(false);
    setThemePopperOpen(false);
  }, [open]);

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

  // Fetch the invite dialog while the menu is open, so it opens at once.
  useEffect(() => {
    if (open && canInvite) AllActionForm.preload();
  }, [open, canInvite]);

  return (
    <Box sx={{ px: 0.5, width: collapsed ? "48px" : "auto" }}>
      {/* ---- Trigger button ---- */}
      <ButtonBase
        component="button"
        type="button"
        disableRipple
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={`${wsDisplayLabel}, workspace menu`}
        sx={{
          display: "flex",
          textAlign: "left",
          borderRadius: "6px",
          width: "100%",
          "&:hover": { backgroundColor: "action.hover" },
          ...focusVisibleSx,
        }}
        onClick={() => setOpen(!open)}
      >
        <Box
          component="span"
          sx={{
            display: "flex",
            alignItems: "center",
            gap: 1,
            borderRadius: "6px",
            px: 0.75,
            height: 28,
            width: "100%",
            justifyContent: collapsed ? "center" : "space-between",
          }}
          ref={anchorEl}
        >
          <Avatar
            component="span"
            variant="rounded"
            sx={{
              width: 20,
              height: 20,
              borderRadius: "4px",
            }}
          >
            <Typography
              component="span"
              fontSize={10}
              fontWeight={600}
              color="text.primary"
            >
              {wsDisplayLabel?.slice(0, 1)}
            </Typography>
          </Avatar>

          {!collapsed && (
            <Typography
              component="span"
              fontSize={11}
              lineHeight="18px"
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
              sx={{ width: "20px", height: "20px" }}
            />
          )}
        </Box>
      </ButtonBase>

      {/* ---- Popover dropdown ---- */}
      <Popover
        open={open}
        // An open submenu renders outside this menu. Without this, the focus
        // trap would pull focus straight back out of it.
        disableEnforceFocus={submenuOpen}
        onClose={() => {
          setOpen(false);
          closeAllPoppers();
        }}
        anchorEl={anchorEl.current}
        anchorOrigin={{ vertical: 26, horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            sx: {
              borderRadius: "8px",
              mt: 0.5,
              width: 240,
              py: 0.5,
            },
          },
        }}
      >
        {/* ============ WORKSPACE section ============ */}
        <SectionHeader
          label="Workspace"
          addLabel="Create workspace"
          onAdd={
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
            expanded={wsPopperOpen}
            onClick={pinWorkspaces}
            onKeyDown={onArrowRight(pinWorkspaces)}
            onMouseEnter={(e) => {
              releasePinnedFocus(e.currentTarget);
              showWorkspaces(e.currentTarget);
            }}
            onMouseLeave={() => {
              if (wsPinned) return;
              wsPopperTimeoutRef.current = setTimeout(
                () => setWsPopperOpen(false),
                100,
              );
            }}
          />
        )}

        {/* Invite members */}
        {canInvite && (
          <MenuRow
            icon={
              <Iconify
                icon="solar:add-linear"
                sx={{ width: 14, height: 14, color: "text.secondary" }}
              />
            }
            title="Invite members"
            onClick={() => {
              trackEvent(Events.workspaceInviteMembersClicked, {
                [PropertyName.click]: "click",
              });
              setInviteFormMounted(true);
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
              sx={{ width: 14, height: 14, color: "text.secondary" }}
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
          addLabel="Create organization"
          onAdd={() => {
            setOpen(false);
            useCreateOrganizationModal.getState().setOpen(true);
          }}
        />

        {/* Current organization with sub-menu */}
        <AvatarRow
          letter={orgDisplayLabel?.slice(0, 1)}
          label={orgDisplayLabel}
          // eslint-disable-next-line no-restricted-syntax -- ds: avatar (organisation)
          color="#b8a068"
          expanded={orgPopperOpen}
          onClick={pinOrganizations}
          onKeyDown={onArrowRight(pinOrganizations)}
          onMouseEnter={(e) => {
            releasePinnedFocus(e.currentTarget);
            showOrganizations(e.currentTarget);
          }}
          onMouseLeave={() => {
            if (orgPinned) return;
            orgPopperTimeoutRef.current = setTimeout(
              () => setOrgPopperOpen(false),
              100,
            );
          }}
        />

        {/* Organization settings */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:settings-linear"
              sx={{ width: 14, height: 14, color: "text.secondary" }}
            />
          }
          title="Organization settings"
          onClick={() => {
            localStorage.setItem(
              "redirect-url-from-settings",
              location.pathname,
            );
            navigate("/dashboard/settings/usage-summary");
            setOpen(false);
            closeAllPoppers(); // Close sub-poppers to prevent hover triggering during navigation
          }}
        />

        <Divider sx={{ my: 0.5 }} />

        {/* ============ ACCOUNT section ============ */}
        <SectionHeader label="Account" />

        {/* User info */}
        <ButtonBase
          component="button"
          type="button"
          disableRipple
          onMouseEnter={() => {
            releasePinnedFocus(null);
            closeAllPoppers();
          }}
          onClick={() => {
            setOpen(false);
            closeAllPoppers();
            navigate("/dashboard/settings/profile-settings");
          }}
          sx={rowSx}
        >
          <Avatar
            component="span"
            aria-hidden
            sx={{
              width: 24,
              height: 24,
              fontSize: "11px",
              fontWeight: 600,
            }}
          >
            {(user?.name || user?.email || "U")?.slice(0, 1).toUpperCase()}
          </Avatar>
          <Box component="span" sx={{ flex: 1, minWidth: 0 }}>
            <Typography
              component="span"
              fontWeight={500}
              color="text.primary"
              typography="s2_1"
              sx={{
                display: "block",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              }}
            >
              {user?.name || "User"}
            </Typography>
            <Typography
              component="span"
              variant="caption"
              color="text.secondary"
              sx={{
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
                display: "block",
              }}
            >
              {user?.email}
            </Typography>
          </Box>
        </ButtonBase>

        {/* Theme */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:monitor-linear"
              sx={{ width: 14, height: 14, color: "text.secondary" }}
            />
          }
          title="Theme"
          hasSubmenu
          expanded={themePopperOpen}
          onClick={pinThemes}
          onKeyDown={onArrowRight(pinThemes)}
          onMouseEnter={(e) => {
            releasePinnedFocus(e.currentTarget);
            showThemes(e.currentTarget);
          }}
          onMouseLeave={() => {
            if (themePinned) return;
            themePopperTimeoutRef.current = setTimeout(
              () => setThemePopperOpen(false),
              100,
            );
          }}
        />

        {/* Log out */}
        <MenuRow
          icon={
            <Iconify
              icon="solar:logout-linear"
              sx={{ width: 14, height: 14, color: "text.secondary" }}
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
      </Popover>

      {/* ---- Sub-poppers ---- */}
      <Box
        role="presentation"
        onKeyDown={onSubmenuKeyDown}
        sx={{ display: "contents" }}
      >
        <SelectWorkspace
          open={wsPopperOpen}
          anchorEl={wsPopperAnchorEl}
          setOpen={setWsPopperOpen}
          autoFocus={wsAutoFocus}
          ref={wsPopperTimeoutRef}
        />
        <SelectOrganization
          open={orgPopperOpen}
          anchorEl={orgPopperAnchorEl}
          setOpen={setOrgPopperOpen}
          autoFocus={orgAutoFocus}
          ref={orgPopperTimeoutRef}
        />
        <ThemeSelector
          open={themePopperOpen}
          anchorEl={themePopperAnchorEl}
          setOpen={setThemePopperOpen}
          autoFocus={themeAutoFocus}
          pinned={themePinned}
          ref={themePopperTimeoutRef}
        />
      </Box>

      {/* ---- Modals ---- */}
      <ConfirmDialog
        open={deleteModalOpen}
        onClose={() => setDeleteModalOpen(false)}
        title="Are you sure you want to logout?"
        content={
          <Typography color="text.secondary">
            By logging out your current progress will be paused.
          </Typography>
        }
        action={
          <Button
            variant="contained"
            color="error"
            size="small"
            onClick={onLogoutClick}
          >
            Logout
          </Button>
        }
      />
      {inviteFormMounted && (
        <Suspense fallback={null}>
          <AllActionForm
            openActionForm={inviteUser ? { action: "invite-user" } : null}
            onClose={() => setInviteUser(false)}
            requiredKeys={{ email: true, role: true }}
            showInviteLinks
          />
        </Suspense>
      )}
      <CreateOrganizationModal />
    </Box>
  );
};

WorkspaceSwitcher.propTypes = {
  collapsed: PropTypes.bool,
};

export default WorkspaceSwitcher;
