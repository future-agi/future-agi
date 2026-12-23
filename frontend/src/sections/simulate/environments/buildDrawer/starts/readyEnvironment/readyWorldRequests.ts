import { pairingOf } from "../worldFit";
import { displayNameOf } from "./readyWorldText";
import type { AgentFit, ReadyWorld, ToolPairing } from "./readyWorld.types";

export type StartMode = "review" | "run";

interface AdaptationChoice {
  world: ReadyWorld;
  suiteId: string;
  agentVersionId: string;
  agentName: string;
  rows: AgentFit["rows"];
  mode: StartMode;
  idempotencyKey: string;
}

export function buildAdaptationRequest({
  world,
  suiteId,
  agentVersionId,
  agentName,
  rows,
  mode,
  idempotencyKey,
}: AdaptationChoice) {
  const versionSuffix =
    world.versionNumber != null ? ` v${world.versionNumber}` : "";
  const pairing: ToolPairing = pairingOf(rows);
  return {
    suite_id: suiteId,
    agent_version_id: agentVersionId,
    name: `${displayNameOf(world)}${versionSuffix} · ${agentName}`,
    idempotency_key: idempotencyKey,
    pairing,
    mode,
  };
}

export function buildCustomizationRequest(
  world: ReadyWorld,
  change: string,
  sourceSelection?: unknown,
) {
  return {
    suite_id: world.suite.id,
    name: `${displayNameOf(world)} copy`,
    change,
    ...(sourceSelection ? { source_selection: sourceSelection } : {}),
  };
}

/** The key was already used for another request, so the next try needs a new one. */
export const isKeyConflict = (failure: unknown) =>
  typeof failure === "object" &&
  failure !== null &&
  "error" in failure &&
  failure.error === "idempotency_conflict";
