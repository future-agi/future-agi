import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { resetAllUserStores } from "src/utils/auth/clearStores";
import {
  buildDraftKey,
  isPersistableEnvEntry,
  isSecretEnvName,
  readBuildDraft,
  saveBuildDraft,
  splitEnvDraftValues,
} from "../buildDraft";
import CodeEnvValues from "../forms/CodeEnvValues";
import ConnectCodeForm from "../forms/ConnectCodeForm";

const mockBuild = {
  status: "idle",
  sources: {
    uploads: {
      files: [],
      uploading: [],
      done: [],
      failed: [],
      add: vi.fn(),
      remove: vi.fn(),
    },
    knowledge: [],
    policy: {},
    setPolicy: vi.fn(),
    selection: [],
    blocked: false,
    clear: vi.fn(),
    addKnowledgeSelection: vi.fn(),
    addKnowledge: vi.fn(),
    removeKnowledge: vi.fn(),
  },
  result: null,
  readyToSubmit: false,
  canCommit: false,
  keys: null,
  committing: false,
  parallelism: 1,
  parallelismInput: "1",
  parallelismEnabled: false,
  admittedParallelism: undefined,
  setParallelism: vi.fn(),
  error: null,
  valuesToFix: [],
  agentValuesToFix: [],
  valuesRefusedAtBuild: false,
  updateValues: vi.fn(),
  keysAgentId: null,
  agentKeysSaved: false,
  creditExhaustion: { error: null, onUpgrade: vi.fn(), onDismiss: vi.fn() },
  resetPreflight: vi.fn(),
  runPreflight: vi.fn(),
  commitBuild: vi.fn(),
};

vi.mock("../../hooks/usePanelBuild", () => ({
  default: () => mockBuild,
}));

vi.mock("src/sections/agent-playground/connect/GitHubConnectFlow", () => ({
  default: ({ onComplete }) => (
    <button
      type="button"
      data-testid="mock-pick-repo"
      onClick={() =>
        onComplete({
          name: "social-post",
          entry: "agent.py",
          envNames: [
            "SOCIAL_FEED_FILE",
            "ANTHROPIC_API_KEY",
            "DATABASE_URL",
            "GITHUB_PAT",
          ],
          source: { repository: "acme/agent", ref: "main" },
        })
      }
    >
      Pick repo
    </button>
  ),
}));

vi.mock("src/sections/agent-playground/connect/UploadConnectFlow", () => ({
  default: () => <div data-testid="mock-upload-flow" />,
}));

vi.mock("../forms/shared/RunWithAlk", () => ({
  default: () => <div data-testid="mock-run-with-alk" />,
}));

describe("buildDraft environment value persistence", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    mockBuild.resetPreflight.mockReset();
  });

  it("persists only allowlisted non-secret config and excludes secrets, URLs, PATs, and URI credentials", () => {
    const { plainValues, filledSecretNames } = splitEnvDraftValues({
      SOCIAL_FEED_FILE: "/data/feed.json",
      LOG_LEVEL: "info",
      ANTHROPIC_API_KEY: "sk-ant-example-value",
      DATABASE_URL: "postgres://admin:secret@db.internal:5432/app",
      GITHUB_PAT: "ghp_example_token",
      REDIS_CONN: "redis://:pass@cache.internal:6379",
      CUSTOM_UNLISTED: "not-on-allowlist",
      CONFIG_FILE: "https://user:pass@config.internal/file.json",
      EMPTY_KEY: "   ",
    });

    expect(plainValues).toEqual({
      SOCIAL_FEED_FILE: "/data/feed.json",
      LOG_LEVEL: "info",
    });
    expect(filledSecretNames).toEqual([
      "ANTHROPIC_API_KEY",
      "DATABASE_URL",
      "GITHUB_PAT",
      "REDIS_CONN",
      "CUSTOM_UNLISTED",
      "CONFIG_FILE",
    ]);
    expect(isSecretEnvName("SOCIAL_FEED_FILE")).toBe(false);
    expect(isSecretEnvName("DATABASE_URL")).toBe(true);
    expect(isSecretEnvName("GITHUB_PAT")).toBe(true);
    expect(isPersistableEnvEntry("SOCIAL_FEED_FILE", "/data/feed.json")).toBe(
      true,
    );
    expect(
      isPersistableEnvEntry(
        "CONFIG_FILE",
        "https://user:pass@config.internal/file.json",
      ),
    ).toBe(false);
  });

  it("mounts ConnectCodeForm, persists only allowlisted values, and restores with re-enter prompts on remount", () => {
    window.sessionStorage.setItem("workspaceOrgId", "org-1");
    window.sessionStorage.setItem("workspaceId", "ws-1");

    const { unmount } = render(
      <ConnectCodeForm kind="github" item={{ id: "github" }} />,
    );

    fireEvent.click(screen.getByTestId("mock-pick-repo"));

    fireEvent.change(screen.getByTestId("env-value-SOCIAL_FEED_FILE"), {
      target: { value: "/data/feed.json" },
    });
    fireEvent.change(screen.getByTestId("env-value-ANTHROPIC_API_KEY"), {
      target: { value: "sk-ant-never-persist" },
    });
    fireEvent.change(screen.getByTestId("env-value-DATABASE_URL"), {
      target: { value: "postgres://admin:secret@db.internal/app" },
    });
    fireEvent.change(screen.getByTestId("env-value-GITHUB_PAT"), {
      target: { value: "ghp_never_persist" },
    });

    const key = buildDraftKey("github", "form");
    const raw = window.sessionStorage.getItem(key) || "";
    expect(raw).not.toContain("sk-ant-never-persist");
    expect(raw).not.toContain("postgres://admin:secret@db.internal/app");
    expect(raw).not.toContain("ghp_never_persist");

    const saved = readBuildDraft(key);
    expect(saved.form.values).toEqual({ SOCIAL_FEED_FILE: "/data/feed.json" });
    expect(saved.droppedSecrets).toEqual([
      "ANTHROPIC_API_KEY",
      "DATABASE_URL",
      "GITHUB_PAT",
    ]);

    unmount();

    render(<ConnectCodeForm kind="github" item={{ id: "github" }} />);

    expect(screen.getByTestId("env-value-SOCIAL_FEED_FILE")).toHaveValue(
      "/data/feed.json",
    );
    expect(screen.getByTestId("env-value-ANTHROPIC_API_KEY")).toHaveValue("");
    expect(screen.getByTestId("env-value-DATABASE_URL")).toHaveValue("");
    expect(screen.getByTestId("env-value-GITHUB_PAT")).toHaveValue("");
    expect(
      screen.getByTestId("env-reenter-ANTHROPIC_API_KEY"),
    ).toHaveTextContent("Re-enter: ANTHROPIC_API_KEY");
    expect(screen.getByTestId("env-reenter-DATABASE_URL")).toHaveTextContent(
      "Re-enter: DATABASE_URL",
    );
    expect(screen.getByTestId("env-reenter-GITHUB_PAT")).toHaveTextContent(
      "Re-enter: GITHUB_PAT",
    );
  });

  it("scopes drafts per org/workspace and clears all environments.build.* drafts on logout", () => {
    window.sessionStorage.setItem("workspaceOrgId", "org-a");
    window.sessionStorage.setItem("workspaceId", "ws-a");
    const keyA = buildDraftKey("github", "form");
    saveBuildDraft(keyA, { form: { values: { LOG_LEVEL: "debug" } } });

    window.sessionStorage.setItem("workspaceOrgId", "org-b");
    window.sessionStorage.setItem("workspaceId", "ws-b");
    const keyB = buildDraftKey("github", "form");
    expect(keyB).not.toBe(keyA);
    expect(readBuildDraft(keyB)).toBeNull();

    resetAllUserStores();
    expect(window.sessionStorage.getItem(keyA)).toBeNull();
    expect(
      Object.keys(window.sessionStorage).filter((k) =>
        k.startsWith("environments.build."),
      ),
    ).toEqual([]);
  });

  it("clears the re-enter prompt once the user re-enters a dropped value", () => {
    const { rerender } = render(
      <CodeEnvValues
        names={["SOCIAL_FEED_FILE", "ANTHROPIC_API_KEY"]}
        reenterNames={["ANTHROPIC_API_KEY"]}
        values={{ SOCIAL_FEED_FILE: "/data/feed.json", ANTHROPIC_API_KEY: "" }}
        onValues={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
        egress=""
        onEgress={vi.fn()}
      />,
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
        egress=""
        onEgress={vi.fn()}
      />,
    );

    expect(screen.queryByTestId("env-reenter-ANTHROPIC_API_KEY")).toBeNull();
  });
});
