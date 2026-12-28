import { describe, expect, it } from "vitest";

import {
  REPLAY_VIEWER_REASON,
  withoutReplayForRestrictedOrgs,
  withReplayLockedForViewers,
} from "../replayAccess";

const ACTIONS = [
  { id: "replay", label: "Replay Sessions" },
  { id: "annotation-queue", label: "Add to annotation queue" },
];

describe("withoutReplayForRestrictedOrgs", () => {
  it("drops replay for an org restricted to Environments", () => {
    expect(
      withoutReplayForRestrictedOrgs(ACTIONS, true).map((a) => a.id),
    ).toEqual(["annotation-queue"]);
  });

  it("keeps every action for other orgs", () => {
    expect(withoutReplayForRestrictedOrgs(ACTIONS, false)).toEqual(ACTIONS);
  });
});

describe("withReplayLockedForViewers", () => {
  it("disables only the replay action with the viewer reason when canReplay is false", () => {
    expect(withReplayLockedForViewers(ACTIONS, false)).toEqual([
      {
        id: "replay",
        label: "Replay Sessions",
        disabled: true,
        disabledReason: REPLAY_VIEWER_REASON,
      },
      { id: "annotation-queue", label: "Add to annotation queue" },
    ]);
  });

  it("leaves every action untouched when canReplay is true", () => {
    expect(withReplayLockedForViewers(ACTIONS, true)).toEqual(ACTIONS);
  });
});
