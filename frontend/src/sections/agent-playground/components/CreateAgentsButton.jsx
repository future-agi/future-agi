import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { Box, MenuItem, Typography } from "@mui/material";
import { LoadingButton } from "@mui/lab";
import SvgColor from "src/components/svg-color";
import Iconify from "src/components/iconify";
import CustomPopover, { usePopover } from "src/components/custom-popover";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import useConnectAgentPath from "../useConnectAgentPath";
import { useCreateGraph } from "src/api/agent-playground/agent-playground";
import { useAgentPlaygroundStoreShallow } from "../store";

const OPTIONS = [
  {
    id: "playground",
    title: "Playground",
    description:
      "Build and run multi-step AI agent workflows on a drag-and-drop canvas",
    iconSrc: "/assets/icons/navbar/ic_agents.svg",
  },
  {
    id: "connect",
    title: "Connect agents",
    description:
      "Connect an agent that already runs, to test it in simulations",
    iconSrc: "/assets/icons/settings/Integrations_new.svg",
  },
];

const VIEWER_LOCK_COPY = {
  newAgent: "You don't have permission to create or connect agents.",
  playground: "You don't have permission to create playground agents.",
  connect: "You don't have permission to connect agents.",
};

/**
 * "New agent" — build one in the Playground, or connect one that already
 * exists. Viewers cannot create or connect agents; individual permissions gate
 * each option and lock the button when neither is permitted.
 */
export default function CreateAgentsButton({
  canCreatePlayground = true,
  canConnect,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const popover = usePopover();
  const connectPath = useConnectAgentPath();
  const { canEdit } = useSimulationAccess();
  const canConnectAgents = canConnect ?? canEdit;
  const canCreateAny = canCreatePlayground || canConnectAgents;

  const { setCurrentAgent } = useAgentPlaygroundStoreShallow((s) => ({
    setCurrentAgent: s.setCurrentAgent,
  }));

  const { mutate: createGraph, isPending } = useCreateGraph({
    navigate,
    setCurrentAgent,
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graphs"],
      });
    },
  });

  const handleSelect = (id) => {
    if (id === "playground" && !canCreatePlayground) return;
    if (id === "connect" && !canConnectAgents) return;
    popover.onClose();
    if (id === "playground") createGraph();
    else navigate(connectPath);
  };

  return (
    <>
      <ViewerLock locked={!canCreateAny} title={VIEWER_LOCK_COPY.newAgent}>
        <LoadingButton
          variant="contained"
          color="primary"
          size="small"
          loading={isPending}
          disabled={!canCreateAny}
          onClick={canCreateAny ? popover.onOpen : undefined}
          startIcon={
            <SvgColor
              src="/assets/icons/ic_add.svg"
              sx={{ height: 18, width: 18 }}
            />
          }
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={18} />}
        >
          New agent
        </LoadingButton>
      </ViewerLock>

      <CustomPopover
        open={popover.open}
        onClose={popover.onClose}
        arrow="top-right"
        sx={{ width: 340, p: 0.5 }}
      >
        {OPTIONS.map((option) => {
          const disabled =
            option.id === "playground"
              ? !canCreatePlayground
              : !canConnectAgents;
          const lockTitle =
            option.id === "playground"
              ? VIEWER_LOCK_COPY.playground
              : VIEWER_LOCK_COPY.connect;
          return (
            <ViewerLock key={option.id} locked={disabled} title={lockTitle}>
              <MenuItem
                disabled={disabled}
                onClick={() => handleSelect(option.id)}
                sx={{
                  alignItems: "flex-start",
                  gap: 1.5,
                  p: 1.5,
                  borderRadius: 1,
                  whiteSpace: "normal",
                }}
              >
                <SvgColor
                  src={option.iconSrc}
                  sx={{
                    width: 18,
                    height: 18,
                    mt: 0.25,
                    color: "text.secondary",
                    flexShrink: 0,
                  }}
                />
                <Box sx={{ minWidth: 0 }}>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                    {option.title}
                  </Typography>
                  <Typography sx={{ typography: "s2", color: "text.secondary" }}>
                    {option.description}
                  </Typography>
                </Box>
              </MenuItem>
            </ViewerLock>
          );
        })}
      </CustomPopover>
    </>
  );
}

CreateAgentsButton.propTypes = {
  canCreatePlayground: PropTypes.bool,
  canConnect: PropTypes.bool,
};
