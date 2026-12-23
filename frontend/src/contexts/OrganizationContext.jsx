import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import PropTypes from "prop-types";
import axios, { endpoints } from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import { enqueueSnackbar } from "src/components/snackbar";
import logger from "src/utils/logger";
import { useOrganizationUnavailableRecovery } from "./useOrganizationUnavailableRecovery";
import { isWaitlistGated } from "src/auth/waitlist";
import {
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ID,
  SS_KEY_ORG_LEVEL,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_WORKSPACE_DISPLAY_NAME,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_NAME,
  SS_KEY_WORKSPACE_ORG_ID,
  SS_KEY_WORKSPACE_ROLE,
  SS_KEY_WS_LEVEL,
} from "src/utils/sessionKeys";
import { clearWorkspaceStores } from "src/utils/workspaceScopedStorage";

// --- sessionStorage helpers ---------------------------------------------------

function readSessionOrganization() {
  try {
    return {
      id: sessionStorage.getItem(SS_KEY_ORG_ID) || null,
      name: sessionStorage.getItem(SS_KEY_ORG_NAME) || null,
      displayName: sessionStorage.getItem(SS_KEY_ORG_DISPLAY_NAME) || null,
      role: sessionStorage.getItem(SS_KEY_ORG_ROLE) || null,
      orgLevel: (() => {
        const raw = sessionStorage.getItem(SS_KEY_ORG_LEVEL);
        if (raw == null) return null;
        const parsed = parseInt(raw, 10);
        return Number.isNaN(parsed) ? null : parsed;
      })(),
    };
  } catch {
    return {
      id: null,
      name: null,
      displayName: null,
      role: null,
      orgLevel: null,
    };
  }
}

function writeSessionOrganization({ id, name, displayName, role, orgLevel }) {
  try {
    if (id) sessionStorage.setItem(SS_KEY_ORG_ID, id);
    else sessionStorage.removeItem(SS_KEY_ORG_ID);

    if (name) sessionStorage.setItem(SS_KEY_ORG_NAME, name);
    else sessionStorage.removeItem(SS_KEY_ORG_NAME);

    if (displayName)
      sessionStorage.setItem(SS_KEY_ORG_DISPLAY_NAME, displayName);
    else sessionStorage.removeItem(SS_KEY_ORG_DISPLAY_NAME);

    if (role) sessionStorage.setItem(SS_KEY_ORG_ROLE, role);
    else sessionStorage.removeItem(SS_KEY_ORG_ROLE);

    if (orgLevel != null) sessionStorage.setItem(SS_KEY_ORG_LEVEL, orgLevel);
    else sessionStorage.removeItem(SS_KEY_ORG_LEVEL);
  } catch {
    // sessionStorage may be unavailable in some contexts (e.g. SSR)
  }
}

function clearSessionOrganization() {
  try {
    sessionStorage.removeItem(SS_KEY_ORG_ID);
    sessionStorage.removeItem(SS_KEY_ORG_NAME);
    sessionStorage.removeItem(SS_KEY_ORG_DISPLAY_NAME);
    sessionStorage.removeItem(SS_KEY_ORG_ROLE);
    sessionStorage.removeItem(SS_KEY_ORG_LEVEL);
  } catch {
    // noop
  }
}

// --- Axios header sync -------------------------------------------------------

function setOrganizationHeader(organizationId) {
  if (organizationId) {
    axios.defaults.headers.common["X-Organization-Id"] = organizationId;
  } else {
    delete axios.defaults.headers.common["X-Organization-Id"];
  }
}

// --- Context -----------------------------------------------------------------

const OrganizationContext = createContext({
  currentOrganizationId: null,
  currentOrganizationName: null,
  currentOrganizationDisplayName: null,
  currentOrganizationRole: null,
  orgLevel: null,
  switchOrganization: async () => {},
  clearOrganization: () => {},
  isReady: false,
});

export function useOrganization() {
  return useContext(OrganizationContext);
}

// --- Provider ----------------------------------------------------------------

export function OrganizationProvider({ children }) {
  const {
    user, authenticated, loading, recoverOrganization, recoveringOrganization,
    notifyRecoveredOrganization,
  } = useAuthContext();
  useOrganizationUnavailableRecovery({ authenticated, recoverOrganization });

  const [organization, setOrganization] = useState(() => {
    // On mount, try sessionStorage first (survives refresh, per-tab)
    const stored = readSessionOrganization();
    if (stored.id) {
      setOrganizationHeader(stored.id);
      return stored;
    }
    return {
      id: null,
      name: null,
      displayName: null,
      role: null,
      orgLevel: null,
    };
  });

  const [isReady, setIsReady] = useState(() => {
    // Ready immediately if sessionStorage had an organization
    return !!readSessionOrganization().id;
  });

  // When user data arrives (login / refresh), seed organization if not already set
  useEffect(() => {
    if (!authenticated || !user || recoveringOrganization) return;
    if (user.requires_org_setup) {
      clearSessionOrganization();
      setOrganizationHeader(null);
      setOrganization({ id: null, name: null, displayName: null, role: null, orgLevel: null });
      setIsReady(true);
      return;
    }

    // If sessionStorage already has an org, trust it (per-tab persistence)
    const stored = readSessionOrganization();
    if (stored.id) {
      // Sync axios header (might have been lost after token refresh)
      setOrganizationHeader(stored.id);
      const updated = { ...stored };
      // Always sync role/level from latest user-info response
      updated.role = user.organization_role || stored.role;
      updated.orgLevel =
        user.org_level != null ? user.org_level : stored.orgLevel;
      setOrganization(updated);
      writeSessionOrganization(updated);
      setIsReady(true);
      return;
    }

    // No sessionStorage → seed from the org list. `is_selected` is the
    // backend's answer; orgs[0] is just DB order.
    let active = true;
    const seedFromMembership = async () => {
      try {
        const response = await axios.get(endpoints.organizations.list);
        if (!active) return;
        const candidate =
          response?.data?.result?.organizations || response?.data;
        const orgs = Array.isArray(candidate) ? candidate : [];
        if (orgs.length > 0) {
          const selected = orgs.find((org) => org.is_selected) || orgs[0];
          const initial = {
            id: selected.id,
            name: selected.name || null,
            displayName: selected.display_name || null,
            role: selected.role || user.organization_role || null,
            orgLevel:
              selected.level != null
                ? selected.level
                : user.org_level != null
                  ? user.org_level
                  : null,
          };
          setOrganization(initial);
          writeSessionOrganization(initial);
          setOrganizationHeader(initial.id);
        }
        setIsReady(true);
      } catch (error) {
        if (active) {
          logger.error("Failed to seed organization from membership:", error);
          setIsReady(true);
        }
      }
    };
    // Gated users never call the org list; it re-runs once the user is let in.
    if (isWaitlistGated(user)) {
      setIsReady(true);
      return;
    }
    seedFromMembership();
    return () => { active = false; };
  }, [authenticated, user, recoveringOrganization]);

  // Switch organization — called from UI
  const switchOrganization = useCallback(async (newOrganizationId) => {
    try {
      // Asked under the destination organization. The tab's workspace
      // belongs to the organization being left, so this request names no
      // workspace: null keeps the tab's default workspace header off it. The
      // tab's defaults and storage change only after the switch succeeds; a
      // refused switch leaves the tab on its organization.
      const response = await axios.post(
        endpoints.organizations.switch,
        { organization_id: newOrganizationId },
        {
          headers: {
            "X-Organization-Id": newOrganizationId,
            "X-Workspace-Id": null,
          },
        },
      );

      const result = response?.data?.result || response?.data || {};
      const orgData = result.organization || {};
      const wsData = result.workspace || {};

      const newOrg = {
        id: orgData.id || newOrganizationId,
        name: orgData.name || null,
        displayName: orgData.display_name || orgData.name || null,
        role: result.org_role || null,
        orgLevel: result.org_level != null ? result.org_level : null,
      };

      // 1. Update organization sessionStorage
      clearWorkspaceStores();
      writeSessionOrganization(newOrg);

      // 2. Update organization axios header
      setOrganizationHeader(newOrg.id);

      // 3. Re-point the workspace at the new org, or drop the old org's.
      if (wsData.id) {
        sessionStorage.setItem(SS_KEY_WORKSPACE_ID, wsData.id);
        sessionStorage.setItem(SS_KEY_WORKSPACE_NAME, wsData.name || "");
        sessionStorage.setItem(
          SS_KEY_WORKSPACE_DISPLAY_NAME,
          wsData.display_name || wsData.name || "",
        );
        sessionStorage.setItem(SS_KEY_WORKSPACE_ORG_ID, newOrg.id);
        if (result.workspace_role) {
          sessionStorage.setItem(SS_KEY_WORKSPACE_ROLE, result.workspace_role);
        } else {
          sessionStorage.removeItem(SS_KEY_WORKSPACE_ROLE);
        }
        sessionStorage.removeItem(SS_KEY_WS_LEVEL);
        axios.defaults.headers.common["X-Workspace-Id"] = wsData.id;
      } else {
        sessionStorage.removeItem(SS_KEY_WORKSPACE_ID);
        sessionStorage.removeItem(SS_KEY_WORKSPACE_NAME);
        sessionStorage.removeItem(SS_KEY_WORKSPACE_DISPLAY_NAME);
        sessionStorage.removeItem(SS_KEY_WORKSPACE_ROLE);
        sessionStorage.removeItem(SS_KEY_WS_LEVEL);
        sessionStorage.removeItem(SS_KEY_WORKSPACE_ORG_ID);
        delete axios.defaults.headers.common["X-Workspace-Id"];
      }

      // 4. Hard refresh — clears all React state, query cache, component trees
      window.location.assign("/dashboard/develop");
    } catch (error) {
      logger.error("Organization switch failed:", error);
      enqueueSnackbar(
        error?.response?.data?.result ||
          error?.message ||
          "Failed to switch organization",
        { variant: "error" },
      );
      throw error;
    }
  }, []);

  // Clear organization (logout, etc.)
  const clearOrganization = useCallback(() => {
    clearSessionOrganization();
    setOrganizationHeader(null);
    setOrganization({
      id: null,
      name: null,
      displayName: null,
      role: null,
      orgLevel: null,
    });
    setIsReady(false);
  }, []);

  // Clear on logout (but NOT during initial auth loading — sessionStorage
  // must survive page refreshes for org switching to work correctly)
  useEffect(() => {
    if (!authenticated && !loading) {
      clearOrganization();
    }
  }, [authenticated, loading, clearOrganization]);

  const value = useMemo(
    () => ({
      currentOrganizationId: organization.id,
      currentOrganizationName: organization.name,
      currentOrganizationDisplayName: organization.displayName,
      currentOrganizationRole: organization.role,
      orgLevel: organization.orgLevel,
      switchOrganization,
      clearOrganization,
      isReady,
    }),
    [organization, switchOrganization, clearOrganization, isReady],
  );

  const hideChildren = recoveringOrganization ||
    (authenticated && organization.id !== readSessionOrganization().id);

  useEffect(() => {
    // Passive effects run after the child snackbar host has committed. The
    // same gate also waits for the recovered organization state to be seeded.
    if (authenticated && !hideChildren) notifyRecoveredOrganization?.();
  }, [authenticated, hideChildren, notifyRecoveredOrganization, user]);

  return (
    <OrganizationContext.Provider value={value}>
      {hideChildren ? null : children}
    </OrganizationContext.Provider>
  );
}

OrganizationProvider.propTypes = {
  children: PropTypes.node,
};
