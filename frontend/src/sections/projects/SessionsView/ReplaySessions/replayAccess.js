import { REPLAY_ACTION_ID } from "./constants";

export const REPLAY_VIEWER_REASON = "Viewers can't start a replay.";

// Replay creates an agent definition, scenarios and a Run Simulation run, all
// hidden from an org restricted to Environments, so it has no replay action.
export function withoutReplayForRestrictedOrgs(
  actions,
  restrictSimulateToEnvironments,
) {
  return restrictSimulateToEnvironments
    ? actions.filter((action) => action.id !== REPLAY_ACTION_ID)
    : actions;
}

// Replay writes to the workspace (agent, scenarios, run); a read-only role is refused.
export function withReplayLockedForViewers(actions, canReplay) {
  return canReplay
    ? actions
    : actions.map((action) =>
        action.id === REPLAY_ACTION_ID
          ? { ...action, disabled: true, disabledReason: REPLAY_VIEWER_REASON }
          : action,
      );
}
