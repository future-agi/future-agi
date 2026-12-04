import { describe, expect, it } from "vitest";

import { formatAgentVersionLabel } from "../agentVersionLabel";

describe("formatAgentVersionLabel (X2)", () => {
  it("appends branch @ 7-char sha for GitHub-backed pinned versions", () => {
    expect(
      formatAgentVersionLabel(
        {
          id: "v8-id",
          label: "v8",
          git_ref: "main",
          commit_sha: "b2ca42d999888777",
        },
        "v8",
      ),
    ).toBe("v8 · main @ b2ca42d");
  });

  it("returns plain version label when git metadata is absent", () => {
    expect(formatAgentVersionLabel({ id: "v4-id", label: "v4" }, "v4")).toBe(
      "v4",
    );
    expect(formatAgentVersionLabel(null, "v2")).toBe("v2");
    expect(formatAgentVersionLabel(null, null)).toBeNull();
  });

  it("handles git_ref without commit_sha and vice versa", () => {
    expect(
      formatAgentVersionLabel({ label: "v3", git_ref: "release/1.2" }),
    ).toBe("v3 · release/1.2");
    expect(
      formatAgentVersionLabel({ label: "v3", commit_sha: "deadbeef1234" }),
    ).toBe("v3 · deadbee");
  });
});
