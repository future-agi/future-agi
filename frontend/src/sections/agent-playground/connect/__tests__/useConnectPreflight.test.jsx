import { describe, it, expect, vi, beforeEach } from "vitest";
import { useEffect } from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { preflightHarnessJob } from "src/api/harness/harness";
import { prepareSourceForBuild } from "src/sections/simulate/environments/hooks/prepareSourceForBuild";
import useConnectPreflight, {
  hasRejectedKeys,
  uncheckedKeys,
} from "../useConnectPreflight";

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
const passed = (id) => ({ id, status: "passed", missing: [] });

describe("uncheckedKeys", () => {
  it("names the keys when they are all that failed", () => {
    expect(
      uncheckedKeys({
        ready_to_submit: false,
        checks: [
          passed("source"),
          failed("credentials_present", ["OPENAI_API_KEY"]),
          failed("credentials_valid", ["VAPI_API_KEY"]),
        ],
        credentials: {
          probe: [
            {
              provider: "anthropic",
              ok: false,
              unverified: true,
              aliases: ["ANTHROPIC_API_KEY"],
            },
            { provider: "vapi_target", ok: false, aliases: ["VAPI_AGENT"] },
          ],
        },
      }),
    ).toEqual(["OPENAI_API_KEY", "VAPI_API_KEY", "ANTHROPIC_API_KEY"]);
  });

  it("counts keys stored on the connected agent as keys", () => {
    expect(
      uncheckedKeys({
        ready_to_submit: false,
        checks: [failed("connected_agent_keys", ["RETELL_API_KEY"])],
      }),
    ).toEqual(["RETELL_API_KEY"]);
  });

  it("is null when the source, packaging or agent lookup failed too", () => {
    ["source", "packaging", "provider_target", "credential_files"].forEach(
      (id) =>
        expect(
          uncheckedKeys({
            ready_to_submit: false,
            checks: [failed("credentials_present", ["X_KEY"]), failed(id)],
          }),
        ).toBeNull(),
    );
  });

  it("is null when preflight passed or reported no failed check", () => {
    expect(uncheckedKeys({ ready_to_submit: true, checks: [] })).toBeNull();
    expect(
      uncheckedKeys({ ready_to_submit: false, checks: [passed("source")] }),
    ).toBeNull();
    expect(uncheckedKeys(undefined)).toBeNull();
  });
});

describe("hasRejectedKeys", () => {
  it("is true when a key probe failed and is not retryable", () => {
    expect(
      hasRejectedKeys({
        ready_to_submit: false,
        credentials: {
          probe: [
            {
              provider: "anthropic",
              ok: false,
              retryable: false,
              aliases: ["ANTHROPIC_API_KEY"],
            },
          ],
        },
      }),
    ).toBe(true);
  });

  it("is false for retryable probes, target probes, or ready results", () => {
    expect(
      hasRejectedKeys({
        ready_to_submit: false,
        credentials: {
          probe: [
            {
              provider: "anthropic",
              ok: false,
              retryable: true,
              aliases: ["ANTHROPIC_API_KEY"],
            },
            {
              provider: "vapi_target",
              ok: false,
              retryable: false,
              aliases: ["VAPI_AGENT"],
            },
          ],
        },
      }),
    ).toBe(false);
    expect(
      hasRejectedKeys({
        ready_to_submit: true,
        credentials: {
          probe: [{ provider: "anthropic", ok: false, retryable: false }],
        },
      }),
    ).toBe(false);
  });

  it("sets keysRejected on the hook when only a rejected key failed preflight", async () => {
    preflightHarnessJob.mockResolvedValue({
      ready_to_submit: false,
      checks: [failed("credentials_valid", ["ANTHROPIC_API_KEY"])],
      credentials: {
        probe: [
          {
            provider: "anthropic",
            ok: false,
            retryable: false,
            aliases: ["ANTHROPIC_API_KEY"],
          },
        ],
      },
    });
    const { result } = renderHook(() => useConnectPreflight(), { wrapper });

    await act(() => result.current.run({}));

    await waitFor(() => expect(result.current.status).toBe("done"));
    expect(result.current.keysUnchecked).toEqual(["ANTHROPIC_API_KEY"]);
    expect(result.current.keysRejected).toBe(true);
  });
});
