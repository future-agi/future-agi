import { describe, expect, it } from "vitest";

import { ModelHubSkillsPublishCreateBody } from "src/generated/api-contracts/api.zod";

// A caller that parses its push body with the generated schema and sends the
// parsed result must keep the dry run and the head guard. If the schema drops
// them, the request becomes a real, unguarded publish.

const files = [{ path: "SKILL.md", content: "---\nname: help-desk\n---\n" }];
const digest = `sha256:${"a".repeat(64)}`;

describe("generated push request schema", () => {
  it("keeps dry_run and both head fields", () => {
    const parsed = ModelHubSkillsPublishCreateBody.parse({
      files,
      dry_run: true,
      expected_head_version: 3,
      expected_head_digest: digest,
    });
    expect(parsed).toMatchObject({
      dry_run: true,
      expected_head_version: 3,
      expected_head_digest: digest,
    });
  });

  it("keeps a null head guard, which requires no published version", () => {
    const parsed = ModelHubSkillsPublishCreateBody.parse({
      files,
      expected_head_version: null,
      expected_head_digest: null,
    });
    expect(parsed).toHaveProperty("expected_head_version", null);
    expect(parsed).toHaveProperty("expected_head_digest", null);
  });

  it("rejects a dry_run that is not a JSON boolean", () => {
    for (const value of [0, 1, "off", "false", "true"]) {
      expect(
        ModelHubSkillsPublishCreateBody.safeParse({ files, dry_run: value })
          .success,
      ).toBe(false);
    }
  });
});
