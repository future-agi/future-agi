import { describe, it, expect, vi, beforeEach } from "vitest";
import { useEffect } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { preflightHarnessJob } from "src/api/harness/harness";
import { prepareSourceForBuild } from "src/sections/simulate/environments/hooks/prepareSourceForBuild";
import useConnectPreflight from "../useConnectPreflight";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/pages/dashboard/harness/harnessShared", () => ({
  errorMessage: (e) => String(e),
}));
vi.mock("src/api/harness/harness", () => ({ preflightHarnessJob: vi.fn() }));
vi.mock("src/api/simulate-environments/preflightPayload", () => ({
  draftToPreflightPayload: () => ({ payload: {} }),
}));
vi.mock(
  "src/sections/simulate/environments/hooks/prepareSourceForBuild",
  () => ({ prepareSourceForBuild: vi.fn() }),
);

beforeEach(() => {
  preflightHarnessJob.mockReset();
  preflightHarnessJob.mockResolvedValue({ ready_to_submit: true });
  prepareSourceForBuild.mockReset();
  prepareSourceForBuild.mockResolvedValue({ draft: {}, credentialValues: {} });
});

const wrapper = ({ children }) => (
  <QueryClientProvider
    client={
      new QueryClient({ defaultOptions: { mutations: { retry: false } } })
    }
  >
    {children}
  </QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

function useFlowCheck(checkedInputs) {
  const check = useConnectPreflight();
  const resetCheck = check.reset;
  useEffect(() => {
    resetCheck();
  }, [checkedInputs, resetCheck]);
  return check;
}

describe("useConnectPreflight inside a flow that resets on input changes", () => {
  it("sends the check once and is ready when it passes", async () => {
    const { result } = renderHook(({ inputs }) => useFlowCheck(inputs), {
      wrapper,
      initialProps: { inputs: "repo@main" },
    });

    await act(() => result.current.run({}));

    await waitFor(() => expect(result.current.ready).toBe(true));
    expect(preflightHarnessJob).toHaveBeenCalledTimes(1);
    expect(result.current.status).toBe("done");
  });

  it("clears a passed check when an input changes", async () => {
    const { result, rerender } = renderHook(
      ({ inputs }) => useFlowCheck(inputs),
      { wrapper, initialProps: { inputs: "repo@main" } },
    );
    await act(() => result.current.run({}));
    await waitFor(() => expect(result.current.ready).toBe(true));

    rerender({ inputs: "repo@dev" });

    await waitFor(() => expect(result.current.status).toBe("idle"));
    expect(result.current.ready).toBe(false);
  });
});

const failed = (id, missing = []) => ({ id, status: "failed", missing });

describe("useConnectPreflight key gate", () => {
  const runWith = async (report) => {
    preflightHarnessJob.mockResolvedValue(report);
    const { result } = renderHook(() => useConnectPreflight(), { wrapper });
    await act(() => result.current.run({}));
    await waitFor(() => expect(result.current.status).toBe("done"));
    return result.current;
  };

  it("blocks Connect when the provider rejected a key", async () => {
    const check = await runWith({
      ready_to_submit: false,
      checks: [failed("credentials_valid", ["ANTHROPIC_API_KEY"])],
      credentials: {
        probe: [
          {
            provider: "anthropic",
            label: "Anthropic",
            ok: false,
            rejected: true,
            aliases: ["ANTHROPIC_API_KEY"],
          },
        ],
      },
    });

    expect(check.keys).toMatchObject({
      blocked: true,
      proceed: false,
      rejected: ["ANTHROPIC_API_KEY"],
      unchecked: [],
      reason: "Anthropic rejected ANTHROPIC_API_KEY. Paste a new value.",
    });
  });

  it("lets Connect go ahead when a key could not be checked", async () => {
    const check = await runWith({
      ready_to_submit: false,
      checks: [failed("credentials_valid", [])],
      credentials: {
        probe: [
          {
            provider: "anthropic",
            label: "Anthropic",
            ok: false,
            retryable: true,
            aliases: ["ANTHROPIC_API_KEY"],
          },
        ],
      },
    });

    expect(check.ready).toBe(false);
    expect(check.keys).toMatchObject({
      blocked: false,
      proceed: true,
      unchecked: ["ANTHROPIC_API_KEY"],
    });
  });

  it("has no key gate until a check has finished", () => {
    const { result } = renderHook(() => useConnectPreflight(), { wrapper });

    expect(result.current.keys).toBeNull();
  });

  it("keeps ready and keys.proceed false when any check has status=block alongside failed or unchecked credentials", async () => {
    const check = await runWith({
      ready_to_submit: false,
      checks: [
        {
          id: "source.secret_in_repo",
          status: "block",
          reason_code: "secret_in_repo",
        },
        failed("credentials_valid", []),
      ],
      credentials: {
        probe: [
          {
            provider: "openai",
            label: "OpenAI",
            ok: false,
            retryable: true,
            aliases: ["OPENAI_API_KEY"],
          },
        ],
      },
    });

    expect(check.ready).toBe(false);
    expect(check.keys.proceed).toBe(false);
  });

  it("sets ready false when ready_to_submit is true but required keys are missing with warn status", async () => {
    const check = await runWith({
      ready_to_submit: true,
      verdict: "warn",
      checks: [
        {
          id: "credentials_present",
          status: "warn",
          missing: ["OPENAI_API_KEY"],
          reason_code: "missing_env_values",
        },
      ],
      credentials: {
        requirements: [
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "missing",
          },
        ],
        probe: [],
        credential_choices: [],
      },
    });

    expect(check.ready).toBe(false);
    expect(check.keys).toMatchObject({
      blocked: true,
      proceed: false,
      missing: ["OPENAI_API_KEY"],
    });
  });

  it("keeps ready false while keys.proceed stays true when unchecked probes return warn with ready_to_submit true", async () => {
    const check = await runWith({
      ready_to_submit: true,
      verdict: "warn",
      checks: [{ id: "credentials_valid", status: "warn", missing: [] }],
      credentials: {
        requirements: [],
        credential_choices: [],
        probe: [
          {
            provider: "anthropic",
            label: "Anthropic",
            ok: false,
            retryable: true,
            aliases: ["ANTHROPIC_API_KEY"],
          },
        ],
      },
    });

    expect(check.ready).toBe(false);
    expect(check.keys).toMatchObject({
      blocked: false,
      proceed: true,
      unchecked: ["ANTHROPIC_API_KEY"],
    });
  });
});
