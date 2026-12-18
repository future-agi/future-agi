import { Box, Button, Skeleton, Typography } from "@mui/material";
import SwitcherSubmenu from "./SwitcherSubmenu";
import {
  NoMatches,
  SwitcherRow,
  SwitcherSearch,
  listPanelSx,
  listScrollSx,
  rowTextSx,
  touchTargetSx,
  useListSearch,
} from "./SwitcherList";
import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useWorkspacesList } from "src/api/workspaces/list";
import SVGColor from "src/components/svg-color";
import { useCreateWorkspaceModal } from "../states";
import { useScrollEnd } from "../../../hooks/use-scroll-end";
import { ShowComponent } from "../../../components/show";
import { Events, PropertyName, trackEvent } from "src/utils/Mixpanel";
import { isPrototypeMode } from "src/utils/prototype";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useLocation } from "react-router";
import { usePendingSave } from "src/sections/gateway/hooks/usePendingSave";
import {
  markWorkspaceSwitchFocus,
  workspaceSwitchLanding,
} from "./switchFocus";
import {
  requestWorkspaceChoice,
  applyWorkspaceChoice,
} from "./workspaceChoice";

const SelectWorkspaceChild = React.forwardRef(
  ({ setOpen, switchingRef }, popperTimeoutRef) => {
    const {
      currentWorkspaceId,
      currentWorkspaceDisplayName,
      wsLevel,
      updateWorkspaceName,
    } = useWorkspace();
    const { orgLevel, currentOrganizationId } = useOrganization();
    const { pathname } = useLocation();
    const panelRef = useRef(null);
    const switchRequest = useRef(null);
    const workspaceSwitch = usePendingSave();
    const retryButtonRef = useRef(null);
    const [isRetrying, setIsRetrying] = useState(false);
    const [retryHasFocus, setRetryHasFocus] = useState(false);
    const canCreateWorkspace = typeof orgLevel === "number" && orgLevel >= 8;

    const {
      data: workspaces,
      fetchNextPage,
      isPending,
      isFetchingNextPage,
      isError,
      isOrgUnavailable,
      refetch,
    } = useWorkspacesList();
    const showFailure = isError || isRetrying;
    const showRetry = !isOrgUnavailable && (showFailure || retryHasFocus);

    // Keep a focused Retry mounted for the recovery render, so focus can move
    // directly to the new list without falling out to the parent dialog.
    useLayoutEffect(() => {
      if (showFailure || !retryHasFocus) return;
      const button = retryButtonRef.current;
      if (button && button === document.activeElement) {
        const group = button.closest('[role="group"]');
        const next =
          group?.querySelector("input, button[aria-pressed]:not(:disabled)") ||
          group;
        next?.focus();
      }
      setRetryHasFocus(false);
    }, [showFailure, retryHasFocus]);

    const retry = async () => {
      if (isRetrying) return;
      setIsRetrying(true);
      try {
        await refetch();
      } finally {
        setIsRetrying(false);
      }
    };

    useEffect(
      () => () => {
        if (switchingRef) switchingRef.current = false;
        switchRequest.current?.abort();
      },
      [switchingRef],
    );

    const clearPendingCloseTimeout = () => {
      if (popperTimeoutRef?.current) {
        clearTimeout(popperTimeoutRef.current);
        popperTimeoutRef.current = null;
      }
    };

    const chooseWorkspace = (workspace) => {
      if (workspace.id === currentWorkspaceId) return;
      if (workspaceSwitch.pending || switchingRef?.current) return;
      clearPendingCloseTimeout();
      const landing = workspaceSwitchLanding(pathname);
      // Guard blur/leave synchronously before disabling the clicked row causes
      // the browser to blur it back into the parent Popover focus trap.
      if (switchingRef) switchingRef.current = true;
      const token = workspaceSwitch.run(
        workspace,
        () => {
          // A retry replaces the old request, even if the server has not replied.
          switchRequest.current?.abort();
          switchRequest.current = new AbortController();
          return requestWorkspaceChoice(
            workspace.id,
            currentWorkspaceId,
            landing,
            switchRequest.current.signal,
          );
        },
        {
          onSuccess: (choice) => {
            if (switchingRef) switchingRef.current = false;
            switchRequest.current = null;
            markWorkspaceSwitchFocus();
            setOpen(false);
            trackEvent(Events.workspaceNewWorkspaceSelected, {
              workspaces: {
                oldWorkSpaceId: currentWorkspaceId,
                newWorkspaceId: workspace.id,
              },
            });
            applyWorkspaceChoice(choice, currentOrganizationId, wsLevel);
          },
          onError: () => {
            if (switchingRef) switchingRef.current = false;
          },
          onStale: () => {
            if (switchingRef) switchingRef.current = false;
          },
        },
      );
      if (!token && !workspaceSwitch.pending && switchingRef) {
        switchingRef.current = false;
      }
      // The row will be disabled. Keep focus inside the flyout so Escape
      // still dismisses it and a successful switch can restore its anchor.
      // Only when focus is already in it (keyboard): after a mouse press the
      // parent popover's focus trap holds focus, and pulling it into this
      // portaled flyout would close it and abort the switch on unmount.
      if (token && panelRef.current?.contains(document.activeElement))
        panelRef.current.focus();
    };

    // Sync sidebar display name with the authoritative workspace list
    useEffect(() => {
      if (!workspaces || !currentWorkspaceId) return;
      const current = workspaces.find((ws) => ws.id === currentWorkspaceId);
      const latestName = current?.display_name || current?.name;
      if (latestName && latestName !== currentWorkspaceDisplayName) {
        updateWorkspaceName(latestName);
      }
    }, [
      workspaces,
      currentWorkspaceId,
      currentWorkspaceDisplayName,
      updateWorkspaceName,
    ]);

    const { setOpen: setCreateWorkspaceModalOpen } = useCreateWorkspaceModal();

    const { query, setQuery, showSearch, visible } = useListSearch(
      workspaces || [],
      (workspace) => workspace.display_name || workspace.name,
    );

    const scrollRef = useScrollEnd(() => {
      // Like Retry, manual pagination can run even when the query is disabled.
      if (isOrgUnavailable || isPending || isFetchingNextPage || isRetrying)
        return;
      fetchNextPage();
    }, [
      fetchNextPage,
      isOrgUnavailable,
      isFetchingNextPage,
      isPending,
      isRetrying,
    ]);

    return (
      <Box
        ref={panelRef}
        tabIndex={-1}
        onMouseDown={clearPendingCloseTimeout}
        onPointerEnter={(event) => {
          if (event.pointerType !== "mouse") return;
          clearPendingCloseTimeout();
          setOpen(true);
        }}
        onMouseEnter={() => {
          // The anchor row arms its close timer on mouseleave, and browsers
          // fire that compatibility event after this panel's pointerenter.
          // A pointer that jumps straight from the row into the panel (a
          // fast mouse, or a test driver) would otherwise leave the timer
          // armed: the flyout closes 100 ms later and its unmount aborts a
          // switch already sent.
          if (popperTimeoutRef.current) {
            clearTimeout(popperTimeoutRef.current);
            popperTimeoutRef.current = null;
          }
        }}
        onPointerLeave={(event) => {
          if (event.pointerType !== "mouse") return;
          if (workspaceSwitch.pending || switchingRef?.current) return;
          if (event.currentTarget.contains(document.activeElement)) return;
          // Add a small delay before closing
          popperTimeoutRef.current = setTimeout(() => {
            setOpen(false);
          }, 100);
        }}
        sx={listPanelSx}
      >
        {workspaceSwitch.pending && (
          <Typography
            role="status"
            sx={{ ...rowTextSx, px: 1, py: 0.5, overflowWrap: "anywhere" }}
          >
            Switching to {workspaceSwitch.submitted.name}…
          </Typography>
        )}
        {workspaceSwitch.error && (
          <Box sx={{ px: 1 }}>
            <Typography role="alert" sx={rowTextSx}>
              {workspaceSwitch.timedOut
                ? "The server did not reply."
                : "Couldn't switch workspaces."}
            </Typography>
            <Button
              size="small"
              sx={touchTargetSx}
              onClick={() => chooseWorkspace(workspaceSwitch.submitted)}
            >
              Try again
            </Button>
          </Box>
        )}
        {showSearch && (
          <SwitcherSearch
            label="Search workspaces"
            value={query}
            onChange={setQuery}
          />
        )}
        <Box sx={listScrollSx} ref={scrollRef}>
          <ShowComponent condition={isPending && !isRetrying}>
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px" }}
              height={20}
            />
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px" }}
              height={20}
            />
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px" }}
              height={20}
            />
          </ShowComponent>
          {(showFailure || showRetry) && (
            <Box sx={{ px: 1 }}>
              {showFailure && (
                <Typography
                  role="alert"
                  sx={{ ...rowTextSx, color: "text.secondary" }}
                >
                  {workspaces?.length
                    ? "Couldn't refresh workspaces."
                    : "Couldn't load workspaces."}
                </Typography>
              )}
              {showRetry && (
                <Button
                  ref={retryButtonRef}
                  size="small"
                  aria-disabled={isRetrying}
                  onClick={retry}
                  onFocus={() => setRetryHasFocus(true)}
                  onBlur={() => setRetryHasFocus(false)}
                  sx={touchTargetSx}
                >
                  {isRetrying ? "Trying again…" : "Try again"}
                </Button>
              )}
            </Box>
          )}
          {!isPending &&
            !isError &&
            !isRetrying &&
            workspaces?.length === 0 && (
              <Typography sx={{ ...rowTextSx, color: "text.secondary", px: 1 }}>
                No workspaces available.
              </Typography>
            )}
          <ShowComponent condition={!isPending}>
            {visible.map((workspace) => (
              <SwitcherRow
                key={workspace.id}
                name={workspace.display_name || workspace.name}
                role={workspace.user_ws_role}
                current={workspace.id === currentWorkspaceId}
                disabled={workspaceSwitch.pending}
                onClick={() =>
                  chooseWorkspace({
                    id: workspace.id,
                    name: workspace.display_name || workspace.name,
                  })
                }
              />
            ))}
            {showSearch && visible.length === 0 && <NoMatches />}
          </ShowComponent>
          <ShowComponent condition={isFetchingNextPage}>
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px", height: "20px", minHeight: "20px" }}
            />
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px", height: "20px", minHeight: "20px" }}
            />
            <Skeleton
              variant="rectangular"
              sx={{ borderRadius: "4px", height: "20px", minHeight: "20px" }}
            />
          </ShowComponent>
        </Box>
        <Box>
          {/* L7b absent-sweep: not mocked, so absent in prototype builds. */}
          <ShowComponent condition={canCreateWorkspace && !isPrototypeMode()}>
            <Button
              variant="text"
              color="primary"
              fullWidth
              size="medium"
              disabled={workspaceSwitch.pending}
              startIcon={
                <SVGColor
                  src="/assets/icons/ic_add.svg"
                  sx={{ color: "inherit" }}
                />
              }
              sx={{
                justifyContent: "flex-start",
                ...touchTargetSx,
              }}
              onClick={() => {
                trackEvent(Events.workspaceCreateClicked, {
                  [PropertyName.click]: "click",
                });
                setCreateWorkspaceModalOpen(true);
              }}
            >
              Create workspace
            </Button>
          </ShowComponent>
        </Box>
      </Box>
    );
  },
);

SelectWorkspaceChild.displayName = "SelectWorkspaceChild";

SelectWorkspaceChild.propTypes = {
  setOpen: PropTypes.func,
  switchingRef: PropTypes.shape({ current: PropTypes.bool }),
};

const SelectWorkspace = React.forwardRef(
  ({ open, anchorEl, setOpen, autoFocus, openedByTouch }, popperTimeoutRef) => {
    const switchingRef = useRef(false);
    return (
      <SwitcherSubmenu
        open={open}
        anchorEl={anchorEl}
        setOpen={setOpen}
        autoFocus={autoFocus}
        openedByTouch={openedByTouch}
        preventCloseRef={switchingRef}
        label="Workspaces"
      >
        {(changeOpen) => (
          <SelectWorkspaceChild
            setOpen={changeOpen}
            switchingRef={switchingRef}
            ref={popperTimeoutRef}
          />
        )}
      </SwitcherSubmenu>
    );
  },
);

SelectWorkspace.displayName = "SelectWorkspace";

SelectWorkspace.propTypes = {
  autoFocus: PropTypes.bool,
  openedByTouch: PropTypes.bool,
  open: PropTypes.bool,
  anchorEl: PropTypes.object,
  setOpen: PropTypes.func,
};

export default SelectWorkspace;
