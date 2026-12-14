import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";

const preflightState = vi.hoisted(() => ({ data: undefined }));
const mutatePreflight = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/api/simulate-environments/useRuntimePreflight", () => ({
  useRuntimePreflight: () => ({
    mutate: mutatePreflight,
    reset: vi.fn(),
    data: preflightState.data,
    error: null,
    isPending: false,
  }),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useBuildEnvironment: () => ({ mutate: vi.fn() }),
}));
vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => "key",
}));
vi.mock("src/hooks/use-credit-exhaustion", () => ({
  useCreditExhaustion: () => ({
    exhaustionError: null,
    handleError: () => false,
    handleUpgradeClick: vi.fn(),
    handleDismiss: vi.fn(),
  }),
}));
vi.mock("../../buildDrawer/forms/shared/useBuildSources", () => ({
  default: () => ({ blocked: false, selection: undefined }),
}));
vi.mock("../../store/useEnvironmentsStore", () => ({
  useEnvironmentsStore: () => vi.fn(),
}));

const { default: usePanelBuild } = await import("../usePanelBuild");

const source = (envText, repo = "acme/agent") => ({
  provider: "github",
  repo,
  envText,
});

const sentValues = () => mutatePreflight.mock.lastCall[0].credentialValues;

const run = async (result, next) => {
  await act(async () => {
    result.current.runPreflight(next);
  });
};

const rejectedProbe = (aliases) => ({
  ready_to_submit: false,
  agent_definition_id: "agent-1",
  rejected: aliases,
  credentials: { probe: [] },
  checks: [],
});

describe("usePanelBuild typed values", () => {
  beforeEach(() => {
    mutatePreflight.mockReset();
    preflightState.data = undefined;
  });

  it("keeps a typed value across checks of the same source", async () => {
    const { result } = renderHook(() => usePanelBuild());
    await run(result, source("OPENAI_API_KEY=old"));
    await act(async () => {
      result.current.updateValues({ values: { OPENAI_API_KEY: "typed" } });
    });
    expect(sentValues().OPENAI_API_KEY).toBe("typed");

    await run(result, source("OPENAI_API_KEY=old"));

    expect(sentValues().OPENAI_API_KEY).toBe("typed");
  });

  it("lets an edit of the value it overrides win again", async () => {
    const { result } = renderHook(() => usePanelBuild());
    await run(result, source("OPENAI_API_KEY=old"));
    await act(async () => {
      result.current.updateValues({ values: { OPENAI_API_KEY: "typed" } });
    });

    await run(result, source("OPENAI_API_KEY=edited"));

    expect(sentValues().OPENAI_API_KEY).toBe("edited");
  });

  it("drops a typed value when the source changes", async () => {
    const { result } = renderHook(() => usePanelBuild());
    await run(result, source("OPENAI_API_KEY=old"));
    await act(async () => {
      result.current.updateValues({ values: { OPENAI_API_KEY: "typed" } });
    });

    await run(result, source("OPENAI_API_KEY=old", "acme/other"));

    expect(sentValues().OPENAI_API_KEY).toBe("old");
  });

  it("keeps the other typed values when one is overridden by an edit", async () => {
    const { result } = renderHook(() => usePanelBuild());
    await run(result, source("A=1\nB=2"));
    await act(async () => {
      result.current.updateValues({ values: { A: "typed-a", B: "typed-b" } });
    });

    await run(result, source("A=changed\nB=2"));

    expect(sentValues()).toMatchObject({ A: "changed", B: "typed-b" });
  });
});

describe("usePanelBuild rejected values", () => {
  beforeEach(() => {
    mutatePreflight.mockReset();
  });

  it("fixes a key the form sent in the form, not on the agent", async () => {
    preflightState.data = rejectedProbe(["OPENAI_API_KEY"]);
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OPENAI_API_KEY=sk-dead"));

    expect(result.current.valuesToFix.map((row) => row.name)).toEqual([
      "OPENAI_API_KEY",
    ]);
    expect(result.current.agentValuesToFix).toEqual([]);
    expect(result.current.keysAgentId).toBeNull();
  });

  it("sends a key only the agent holds to the agent", async () => {
    preflightState.data = rejectedProbe(["OPENAI_API_KEY"]);
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OTHER=1"));

    expect(result.current.valuesToFix).toEqual([]);
    expect(result.current.agentValuesToFix.map((row) => row.name)).toEqual([
      "OPENAI_API_KEY",
    ]);
    expect(result.current.keysAgentId).toBe("agent-1");
  });

  it("sends a key the agent holds to the agent even when the form sent it", async () => {
    preflightState.data = {
      ...rejectedProbe(["OPENAI_API_KEY"]),
      checks: [
        {
          id: "connected_agent_keys",
          status: "failed",
          missing: ["OPENAI_API_KEY"],
        },
      ],
    };
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OPENAI_API_KEY=sk-new"));

    expect(result.current.valuesToFix).toEqual([]);
    expect(result.current.agentValuesToFix.map((row) => row.name)).toEqual([
      "OPENAI_API_KEY",
    ]);
    expect(result.current.keysAgentId).toBe("agent-1");
  });

  it("splits one refusal between the form and the agent", async () => {
    preflightState.data = rejectedProbe(["OPENAI_API_KEY", "VAPI_API_KEY"]);
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OPENAI_API_KEY=sk-dead"));

    expect(result.current.valuesToFix.map((row) => row.name)).toEqual([
      "OPENAI_API_KEY",
    ]);
    expect(result.current.agentValuesToFix.map((row) => row.name)).toEqual([
      "VAPI_API_KEY",
    ]);
  });

  it("asks only for the keys the server names as rejected", async () => {
    preflightState.data = {
      ready_to_submit: false,
      rejected: ["VAPI_API_KEY"],
      credentials: {
        probe: [
          {
            provider: "openai",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            rejected: true,
          },
        ],
      },
      checks: [],
    };
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OPENAI_API_KEY=sk-live\nVAPI_API_KEY=sk-dead"));

    expect(result.current.valuesToFix.map((row) => row.name)).toEqual([
      "VAPI_API_KEY",
    ]);
    expect(result.current.agentValuesToFix).toEqual([]);
  });

  it("asks for a file only when the server names it a credential file", async () => {
    preflightState.data = {
      ready_to_submit: false,
      credential_files: ["AGENT_SERVICE_ACCOUNT"],
      credentials: { probe: [] },
      checks: [
        {
          id: "credentials_present",
          status: "failed",
          missing: ["GOOGLE_APPLICATION_CREDENTIALS"],
        },
        {
          id: "credential_files",
          status: "failed",
          missing: ["AGENT_SERVICE_ACCOUNT"],
        },
      ],
    };
    const { result } = renderHook(() => usePanelBuild());

    await run(result, source("OTHER=1"));

    expect(
      result.current.valuesToFix.map(({ name, kind }) => [name, kind]),
    ).toEqual([
      ["AGENT_SERVICE_ACCOUNT", "file"],
      ["GOOGLE_APPLICATION_CREDENTIALS", "value"],
    ]);
  });
});

describe("usePanelBuild key gate", () => {
  beforeEach(() => {
    mutatePreflight.mockReset();
  });

  const keyReport = ({
    ready = false,
    checks = [],
    requirements = [],
    probe = [],
  }) => ({
    ready_to_submit: ready,
    checks: [{ id: "source", status: "passed" }, ...checks],
    credentials: { requirements, probe, credential_choices: [] },
  });
  const openai = (flags) => ({
    provider: "openai",
    label: "OpenAI",
    aliases: ["OPENAI_API_KEY"],
    ok: false,
    ...flags,
  });
  const gateOf = (data) => {
    preflightState.data = data;
    return renderHook(() => usePanelBuild()).result.current;
  };

  it("keeps the build off while a required key is missing", () => {
    const build = gateOf(
      keyReport({
        checks: [
          {
            id: "credentials_present",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        requirements: [
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "missing",
          },
        ],
      }),
    );

    expect(build.canCommit).toBe(false);
    expect(build.keys.reason).toBe(
      "Add the required keys to connect and build: OPENAI_API_KEY",
    );
  });

  it("keeps the build off when the provider rejected a key", () => {
    const build = gateOf(
      keyReport({
        checks: [
          {
            id: "credentials_valid",
            status: "failed",
            missing: ["OPENAI_API_KEY"],
          },
        ],
        probe: [openai({ rejected: true })],
      }),
    );

    expect(build.canCommit).toBe(false);
    expect(build.keys.reason).toBe(
      "OpenAI rejected OPENAI_API_KEY. Paste a new value.",
    );
  });

  it("lets the build go ahead when a key could not be checked", () => {
    const build = gateOf(
      keyReport({
        checks: [{ id: "credentials_valid", status: "failed", missing: [] }],
        probe: [openai({ retryable: true })],
      }),
    );

    expect(build.canCommit).toBe(true);
    expect(build.readyToSubmit).toBe(false);
    expect(build.keys.unchecked).toEqual(["OPENAI_API_KEY"]);
  });

  it("lets the build go ahead when every key is valid", () => {
    const build = gateOf(
      keyReport({ ready: true, probe: [openai({ ok: true })] }),
    );

    expect(build.canCommit).toBe(true);
    expect(build.readyToSubmit).toBe(true);
  });

  it("keeps the build off when a key is missing and another was not checked", () => {
    const build = gateOf(
      keyReport({
        checks: [
          {
            id: "credentials_present",
            status: "failed",
            missing: ["DEEPGRAM_API_KEY"],
          },
          { id: "credentials_valid", status: "failed", missing: [] },
        ],
        probe: [openai({ retryable: true })],
      }),
    );

    expect(build.canCommit).toBe(false);
  });
});

describe("usePanelBuild resetPreflight", () => {
  beforeEach(() => {
    preflightState.data = undefined;
  });

  it("keeps the same resetPreflight across renders", () => {
    const { result, rerender } = renderHook(() => usePanelBuild());
    const first = result.current.resetPreflight;

    rerender();

    expect(result.current.resetPreflight).toBe(first);
  });
});
