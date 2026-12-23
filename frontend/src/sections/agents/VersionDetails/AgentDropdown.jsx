import React, { useRef } from "react";
import DropdownWithSearch from "src/sections/common/DropdownWithSearch";
import AgentSelectDropDown from "./AgentSelectDropDown";
import { useAllAgentDefinitions } from "src/api/agent-definition/agentDefinitions";
import { useNavigate, useParams } from "react-router";
import { Skeleton } from "@mui/material";

export const AgentDropdown = () => {
  const plusRef = useRef(null);
  const { data: agents = [], isLoading } = useAllAgentDefinitions();
  const { agentDefinitionId } = useParams();
  const navigate = useNavigate();
  const selectedAgent = agents.find((a) => a.id === agentDefinitionId) ?? null;

  const renderValue = (agent) => agent?.agent_name || "Select Agent";

  const fetchAgents = (searchText) => {
    const filtered = agents.filter((agent) =>
      agent.agent_name.toLowerCase().includes(searchText.toLowerCase()),
    );
    return { data: filtered, isLoading: false, error: null };
  };
  const handleSelect = (agent) => {
    if (!agent?.id || !agent?.latest_version_id) return;

    navigate(
      `/dashboard/simulate/agent-definitions/${agent.id}?version=${agent?.latest_version_id}`,
      {
        replace: true,
      },
    );
  };

  if (isLoading) {
    return (
      <Skeleton
        variant="rectangular"
        width={180}
        height={32}
        sx={{ borderRadius: 0 }}
      />
    );
  }

  return (
    <DropdownWithSearch
      value={selectedAgent}
      options={[]}
      renderValue={renderValue}
      anchorRef={plusRef}
      ref={plusRef}
      popoverComponent={(props) => (
        <AgentSelectDropDown
          {...props}
          fetchOptions={fetchAgents}
          searchPlaceholder="Search Agent Definition"
          labelText="All Agents"
          onSelect={handleSelect}
          ref={plusRef}
        />
      )}
      sx={{ width: "fit-content" }}
      useCustomStyle
    />
  );
};
