import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  buildDraftKey,
  isSecretEnvName,
  readBuildDraft,
  saveBuildDraft,
  splitEnvDraftValues,
} from "../buildDraft";
import CodeEnvValues from "../forms/CodeEnvValues";

describe("buildDraft environment value persistence", () => {
  it("keeps plain env values while excluding secrets and recording filled secret names", () => {
    const { plainValues, filledSecretNames } = splitEnvDraftValues({
      SOCIAL_FEED_FILE: "/data/feed.json",
      ANTHROPIC_API_KEY: "sk-ant-example-value",
      EMPTY_KEY: "   ",
      OPENAI_API_TOKEN: "tok-example-value",
    });

    expect(plainValues).toEqual({ SOCIAL_FEED_FILE: "/data/feed.json" });
    expect(filledSecretNames).toEqual([
      "ANTHROPIC_API_KEY",
      "OPENAI_API_TOKEN",
    ]);
    expect(isSecretEnvName("SOCIAL_FEED_FILE")).toBe(false);
    expect(isSecretEnvName("ANTHROPIC_API_KEY")).toBe(true);
  });

  it("round-trips non-secret values, egress, and droppedSecrets without storing secret values", () => {
    window.sessionStorage.clear();
    const key = buildDraftKey("github", "form");
    const { plainValues, filledSecretNames } = splitEnvDraftValues({
      SOCIAL_FEED_FILE: "/data/feed.json",
      ANTHROPIC_API_KEY: "sk-ant-never-persist",
    });

    saveBuildDraft(key, {
      picked: { name: "social-post" },
      form: {
        values: plainValues,
        egress: ["api.social.example"],
        scenarioCount: 12,
      },
      droppedSecrets: filledSecretNames,
    });

    const raw = window.sessionStorage.getItem(key) || "";
    expect(raw).not.toContain("sk-ant-never-persist");
    const restored = readBuildDraft(key);
    expect(restored.form.values).toEqual({
      SOCIAL_FEED_FILE: "/data/feed.json",
    });
    expect(restored.form.egress).toEqual(["api.social.example"]);
    expect(restored.form.scenarioCount).toBe(12);
    expect(restored.droppedSecrets).toEqual(["ANTHROPIC_API_KEY"]);
  });

  it("prompts to re-enter secret fields that were filled before reload and clears once entered", () => {
    const { rerender } = render(
      <CodeEnvValues
        names={["SOCIAL_FEED_FILE", "ANTHROPIC_API_KEY"]}
        reenterNames={["ANTHROPIC_API_KEY"]}
        values={{ SOCIAL_FEED_FILE: "/data/feed.json", ANTHROPIC_API_KEY: "" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
        egress={[]}
        onEgress={vi.fn()}
      />,
    );

    expect(screen.getByTestId("env-value-SOCIAL_FEED_FILE")).toHaveValue(
      "/data/feed.json",
    );
    expect(
      screen.getByTestId("env-reenter-ANTHROPIC_API_KEY"),
    ).toHaveTextContent("Re-enter: ANTHROPIC_API_KEY");

    rerender(
      <CodeEnvValues
        names={["SOCIAL_FEED_FILE", "ANTHROPIC_API_KEY"]}
        reenterNames={["ANTHROPIC_API_KEY"]}
        values={{
          SOCIAL_FEED_FILE: "/data/feed.json",
          ANTHROPIC_API_KEY: "sk-ant-reentered",
        }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
        egress={[]}
        onEgress={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("env-reenter-ANTHROPIC_API_KEY")).toBeNull();
  });
});
