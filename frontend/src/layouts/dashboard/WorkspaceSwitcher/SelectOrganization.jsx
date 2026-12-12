import { Box, Button, Skeleton, Typography } from "@mui/material";
import SwitcherSubmenu from "./SwitcherSubmenu";
import {
  NoMatches,
  SwitcherRow,
  SwitcherSearch,
  listPanelSx,
  listScrollSx,
  touchTargetSx,
  rowTextSx,
  useListSearch,
} from "./SwitcherList";
import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { useQuery, useMutation } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import SVGColor from "src/components/svg-color";
import { ShowComponent } from "../../../components/show";
import { useOrganization } from "src/contexts/OrganizationContext";
import { useCreateOrganizationModal } from "../states";
import { Events, trackEvent } from "src/utils/Mixpanel";
import { isPrototypeMode } from "src/utils/prototype";
import { ORG_CREATE_SSO_REASON } from "./orgCreateReason";

const SelectOrganizationChild = React.forwardRef(
  ({ setOpen, canCreateOrganization }, popperTimeoutRef) => {
    const { currentOrganizationId, switchOrganization } = useOrganization();

    const { data, isPending, isError, isFetching, refetch } = useQuery({
      queryFn: () => axios.get(endpoints.organizations.list),
      queryKey: ["organizations-list"],
      staleTime: 30_000,
    });

    const { mutate: doSwitch, isPending: isSwitching } = useMutation({
      mutationFn: (newId) => switchOrganization(newId),
      onSuccess: (_response, newId) => {
        trackEvent(Events.organizationSwitched || "organization_switched", {
          organizations: {
            oldOrganizationId: currentOrganizationId,
            newOrganizationId: newId,
          },
        });
      },
      onError: () => {
        // switchOrganization already shows a snackbar on error
      },
    });

    const organizations = useMemo(() => {
      const result = data?.data?.result || data?.data || {};
      return result.organizations || [];
    }, [data]);

    const { query, setQuery, showSearch, visible } = useListSearch(
      organizations,
      (org) => org.display_name || org.name,
    );

    return (
      <Box
        onPointerEnter={(event) => {
          if (event.pointerType !== "mouse") return;
          if (popperTimeoutRef.current) {
            clearTimeout(popperTimeoutRef.current);
            popperTimeoutRef.current = null;
          }
          setOpen(true);
        }}
        onPointerLeave={(event) => {
          if (event.pointerType !== "mouse") return;
          if (event.currentTarget.contains(document.activeElement)) return;
          popperTimeoutRef.current = setTimeout(() => {
            setOpen(false);
          }, 100);
        }}
        sx={listPanelSx}
      >
        {showSearch && (
          <SwitcherSearch
            label="Search organizations"
            value={query}
            onChange={setQuery}
          />
        )}
        <Box sx={listScrollSx}>
          <ShowComponent condition={isPending}>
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
          {isError && (
            <Box role="alert" sx={{ px: 1 }}>
              <Typography sx={{ ...rowTextSx, color: "text.secondary" }}>
                {organizations.length
                  ? "Could not refresh organizations. Showing the last loaded list."
                  : "Could not load organizations"}
              </Typography>
              <Button
                size="small"
                disabled={isFetching}
                onClick={() => refetch()}
                sx={touchTargetSx}
              >
                {isFetching ? "Trying again…" : "Try again"}
              </Button>
            </Box>
          )}
          {!isPending && !isError && organizations.length === 0 && (
            <Typography sx={{ ...rowTextSx, color: "text.secondary", px: 1 }}>
              No organizations available
            </Typography>
          )}
          <ShowComponent condition={!isPending}>
            {visible.map((org) => (
              <SwitcherRow
                key={org.id}
                name={org.display_name || org.name}
                role={org.role}
                current={org.id === currentOrganizationId}
                disabled={isSwitching}
                onClick={() => {
                  if (isSwitching || org.id === currentOrganizationId) return;
                  setOpen(false);
                  doSwitch(org.id);
                }}
              />
            ))}
            {showSearch && visible.length === 0 && <NoMatches />}
          </ShowComponent>
        </Box>
        {/* L7b absent-sweep: not mocked, so absent in prototype builds. */}
        {!isPrototypeMode() && (
          <Box>
            <Button
              variant="text"
              color="primary"
              fullWidth
              size="medium"
              startIcon={<SVGColor src="/assets/icons/ic_add.svg" />}
              sx={{
                justifyContent: "flex-start",
                ...touchTargetSx,
              }}
              disabled={!canCreateOrganization}
              onClick={() => {
                setOpen(false);
                useCreateOrganizationModal.getState().setOpen(true);
              }}
            >
              Create organization
            </Button>
            {!canCreateOrganization && (
              <Typography
                variant="caption"
                component="p"
                sx={{ px: 1, pb: 0.5, color: "text.secondary" }}
              >
                {ORG_CREATE_SSO_REASON}
              </Typography>
            )}
          </Box>
        )}
      </Box>
    );
  },
);

SelectOrganizationChild.displayName = "SelectOrganizationChild";

SelectOrganizationChild.propTypes = {
  setOpen: PropTypes.func,
  canCreateOrganization: PropTypes.bool,
};

const SelectOrganization = React.forwardRef(
  (
    {
      open,
      anchorEl,
      setOpen,
      autoFocus,
      openedByTouch,
      canCreateOrganization = true,
    },
    popperTimeoutRef,
  ) => (
    <SwitcherSubmenu
      open={open}
      anchorEl={anchorEl}
      setOpen={setOpen}
      autoFocus={autoFocus}
      openedByTouch={openedByTouch}
      label="Organizations"
    >
      {(changeOpen) => (
        <SelectOrganizationChild
          setOpen={changeOpen}
          canCreateOrganization={canCreateOrganization}
          ref={popperTimeoutRef}
        />
      )}
    </SwitcherSubmenu>
  ),
);

SelectOrganization.displayName = "SelectOrganization";

SelectOrganization.propTypes = {
  autoFocus: PropTypes.bool,
  openedByTouch: PropTypes.bool,
  canCreateOrganization: PropTypes.bool,
  open: PropTypes.bool,
  anchorEl: PropTypes.object,
  setOpen: PropTypes.func,
};

export default SelectOrganization;
