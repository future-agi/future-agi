import React from "react";
import { LIST_EMPTY_PT } from "src/sections/common/ux/listPageLayout";
import { useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { LoadingButton } from "@mui/lab";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import useCanEditAgent from "./hooks/useCanEditAgent";
import { useAgentPlaygroundStoreShallow } from "./store";
import { useCreateGraph } from "../../api/agent-playground/agent-playground";

// The first-run state of the Agents list: a fresh visit and a list that
// recovered empty after an error both land here.
export default function AgentEmptyState() {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { canCreate: canCreateAgent } = useCanEditAgent();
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

  return (
    <EmptyLayout
      sx={{ pt: LIST_EMPTY_PT }}
      icon="/assets/icons/navbar/ic_agents.svg"
      title="No agents yet"
      description="Build an agent as a graph of steps, each one building on the last, then test it here."
      link="https://docs.futureagi.com/docs/agent-playground"
      linkText="Read the docs"
      action={
        <CustomTooltip
          show={!canCreateAgent}
          type=""
          size="small"
          title="You don't have permission to create agents."
          arrow
        >
          <span>
            <LoadingButton
              loading={isPending}
              onClick={() => createGraph()}
              disabled={!canCreateAgent}
              size="small"
              variant="contained"
              color="primary"
            >
              Create agent
            </LoadingButton>
          </span>
        </CustomTooltip>
      }
    />
  );
}
