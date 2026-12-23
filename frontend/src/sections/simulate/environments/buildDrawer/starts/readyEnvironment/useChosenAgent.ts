import { useState } from "react";
import { useAgentDetail } from "src/api/agents/agentDetail";
import type {
  LinkedTracingProject,
  TracingNoteAgent,
} from "src/sections/agent-playground/connected/detail/AgentTracingProjectNote";
import { useWorldAgents } from "../AgentPicker";
import type { WorldModality } from "./readyWorld.types";

export interface WorldAgent extends TracingNoteAgent {
  modality?: string | null;
  agentType?: string | null;
}

interface AgentScope {
  modality: WorldModality;
  lockedBenchmark: boolean;
}

/** The person's agent for a world: the ones offered, the one picked and its tracing project. */
export function useChosenAgent({ modality, lockedBenchmark }: AgentScope) {
  const [agentId, setAgentId] = useState<string | null>(null);
  const [connectedId, setConnectedId] = useState<string | null>(null);
  const [linkedByAgent, setLinkedByAgent] = useState<
    Record<string, LinkedTracingProject>
  >({});

  const { data: connected, error: connectedError } =
    useAgentDetail(connectedId);
  const listed: { agents: WorldAgent[]; isLoading: boolean } = useWorldAgents(
    modality,
    { persistedOnly: true },
  );
  // A previously connected agent can be outside the first page of the list.
  const agents: WorldAgent[] =
    connected?.id &&
    connected.agentType === modality &&
    !listed.agents.some((a) => a.id === connected.id)
      ? [
          {
            ...connected,
            id: connected.id,
            name: connected.name ?? "",
            modality: connected.agentType,
          },
          ...listed.agents,
        ]
      : listed.agents;
  const agent = agents.find((a) => a.id === agentId) || null;

  const detail = useAgentDetail(agentId, {
    enabled: Boolean(
      !lockedBenchmark && agentId && agent?.observeProject === undefined,
    ),
  });
  const linkedHere = agentId ? linkedByAgent[agentId] : undefined;
  const known: WorldAgent | null = agent && { ...agent, ...detail.data };
  const observeProject = known?.observeProject ?? linkedHere;
  const effectiveAgent: WorldAgent | null =
    known && observeProject ? { ...known, observeProject } : known;
  const projectKnown = Boolean(
    agent &&
      (agent.observeProject !== undefined ||
        detail.data ||
        (linkedHere && !detail.isLoading)),
  );

  return {
    agents,
    isLoading: listed.isLoading,
    agentId,
    agent,
    effectiveAgent,
    /** The agent to offer a tracing project for, once it's known whether it has one. */
    tracingAgent: !lockedBenchmark && projectKnown ? effectiveAgent : null,
    connectedWrongType:
      connectedId === agentId &&
      Boolean(connected && connected.agentType !== modality),
    connectedUnread: Boolean(connectedError) && !agent,
    choose: setAgentId,
    noteConnected: setConnectedId,
    noteLinked: (id: string, project: LinkedTracingProject) =>
      setLinkedByAgent((was) => ({ ...was, [id]: project })),
  };
}
