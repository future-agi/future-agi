import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import type { AgentChoice } from "src/sections/simulate/epochs/NewEpochDrawer";
import { isExternalAgentSource } from "src/sections/simulate/epochs/epochGroups";

export interface AgentDetailModel {
  id: string;
  name: string;
  agentType: string | null;
  inbound: boolean | null;
  source: string | null;
  environmentCount: number;
}

const HOSTED_PLATFORM_SOURCES = new Set([
  "vapi",
  "retell",
  "bland",
  "livekit",
  "livekit_bridge",
  "eleven_labs",
]);

export const EMPTY_EDITABLE_DESCRIPTION =
  "Start one with New epoch, from Debug failures on a finished run, or with Run Epoch on an Error Feed issue.";

// Epoch changes only agents whose files live in Future AGI (uploaded or GitHub).
const CANT_CHANGE = "outside Future AGI, so an epoch can't change it yet";

// The New epoch picker's short reason an agent can't be picked; null when it can.
export function pickerReasonFor(
  agent: Pick<AgentChoice, "source"> | null | undefined,
): string | null {
  return isExternalAgentSource(agent?.source) ? `Runs ${CANT_CHANGE}` : null;
}

export function toAgentChoice(agent: AgentDetailModel): AgentChoice {
  return {
    id: agent.id,
    name: agent.name,
    modality: agent.agentType ?? null,
    direction:
      agent.agentType === "voice" && typeof agent.inbound === "boolean"
        ? agent.inbound
          ? "inbound"
          : "outbound"
        : null,
    source: agent.source ?? null,
    environmentCount: agent.environmentCount ?? 0,
  };
}

export function emptyDescriptionFor(
  agent: Pick<AgentDetailModel, "source"> | null | undefined,
): string {
  const source = agent?.source;
  if (!isExternalAgentSource(source)) return EMPTY_EDITABLE_DESCRIPTION;
  if (source === "phone") {
    return `This agent is reached by phone ${CANT_CHANGE}. Debug failures on a finished run still gives a diagnosis.`;
  }
  if (source && HOSTED_PLATFORM_SOURCES.has(source)) {
    return `This agent runs on ${sourceLabel(source)} ${CANT_CHANGE}. Debug failures on a finished run still gives a diagnosis.`;
  }
  return `This agent runs ${CANT_CHANGE}. Debug failures on a finished run still gives a diagnosis.`;
}
