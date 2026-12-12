import { describe, expect, it } from "vitest";
import { computeRevisionDiff } from "../lib/revisionDiff";

describe("computeRevisionDiff", () => {
  const live = {
    revision: 3,
    bundle: { sha256: "aaaa1111bbbb2222", files: 14 },
    env: { REGION: "us-central1", MAX_TURNS: "40", LOG_LEVEL: "info" },
    secretRefs: ["OPENAI_API_KEY", "STRIPE_KEY"],
  };

  it("identifies added, removed, and changed env keys, secret refs, and bundle file delta", () => {
    const prev = {
      revision: 2,
      bundle: { sha256: "cccc3333dddd4444", files: 12 },
      env: { REGION: "us-central1", MAX_TURNS: "25", LEGACY_FLAG: "1" },
      secretRefs: ["OPENAI_API_KEY", "OLD_WEBHOOK_SECRET"],
    };

    const diff = computeRevisionDiff(live, prev);
    expect(diff).toEqual({
      fromRevision: 3,
      toRevision: 2,
      bundleChanged: true,
      liveDigest: "aaaa1111bbbb2222",
      targetDigest: "cccc3333dddd4444",
      liveFiles: 14,
      targetFiles: 12,
      fileDelta: -2,
      envAdded: ["LEGACY_FLAG"],
      envRemoved: ["LOG_LEVEL"],
      envChanged: ["MAX_TURNS"],
      secretsAdded: ["OLD_WEBHOOK_SECRET"],
      secretsRemoved: ["STRIPE_KEY"],
      hasChanges: true,
    });
  });

  it("reports hasChanges=false when bundle, env, and secrets match", () => {
    const identical = {
      revision: 1,
      bundle: { sha256: "aaaa1111bbbb2222", files: 14 },
      env: { LOG_LEVEL: "info", MAX_TURNS: "40", REGION: "us-central1" },
      secretRefs: ["STRIPE_KEY", "OPENAI_API_KEY"],
    };
    const diff = computeRevisionDiff(live, identical);
    expect(diff.hasChanges).toBe(false);
    expect(diff.fileDelta).toBe(0);
    expect(diff.envAdded).toEqual([]);
    expect(diff.envRemoved).toEqual([]);
    expect(diff.envChanged).toEqual([]);
    expect(diff.secretsAdded).toEqual([]);
    expect(diff.secretsRemoved).toEqual([]);
  });
});
