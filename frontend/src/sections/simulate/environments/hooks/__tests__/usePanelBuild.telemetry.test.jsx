import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook } from "src/utils/test-utils";
import { Events } from "src/utils/Mixpanel/EventNames";

const mockTrackEvent = vi.hoisted(() => vi.fn());
const preflightState = vi.hoisted(() => ({ data: undefined, error: null }));
const mutatePreflight = vi.hoisted(() => vi.fn());
const mutateBuild = vi.hoisted(() => vi.fn());
const prepareImpl = vi.hoisted(() => vi.fn());

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: mockTrackEvent,
}));
vi.mock("src/api/simulate-environments/useRuntimePreflight", () => ({
  useRuntimePreflight: () => ({
    mutate: mutatePreflight,
    reset: vi.fn(),
    data: preflightState.data,
    error: preflightState.error,
    isPending: false,
  }),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useBuildEnvironment: () => ({ mutate: mutateBuild }),
}));
vi.mock("src/api/harness/harness", () => ({
  harnessIdempotencyKey: () => "idem-key",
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
vi.mock("../prepareSourceForBuild", () => ({
  prepareSourceForBuild: (...args) => prepareImpl(...args),
}));

const { default: usePanelBuild } = await import("../usePanelBuild");
const { NEW_ENVIRONMENT, readReturnToTopic, saveReturnToTopic } = await import(
  "../../workspace/returnToTopic"
);

describe("usePanelBuild funnel telemetry", () => {
  beforeEach(() => {
    mockTrackEvent.mockReset();
    mutatePreflight.mockReset();
    mutateBuild.mockReset();
    prepareImpl.mockReset();
    preflightState.data = undefined;
    preflightState.error = null;
  });

  it("tracks rejected source preparation with reason code", async () => {
    prepareImpl.mockRejectedValueOnce({ response: { status: 422 } });
    const { result } = renderHook(() => usePanelBuild());

    await act(async () => {
      await result.current.runPreflight({
        provider: "github",
        repo: "acme/app",
      });
    });

    expect(mockTrackEvent).toHaveBeenCalledWith(
      Events.simulateBuildSourcePrepared,
      {
        status: "rejected",
        source_kind: "github",
        reason_code: "validation_error",
      },
    );
  });

  it("tracks accepted source, preflight result, and submitted build env_id", async () => {
    prepareImpl.mockResolvedValueOnce({
      draft: { provider: "github", parallelism: 1 },
      credentialValues: {},
    });
    mutatePreflight.mockImplementation(() => {
      preflightState.data = {
        ready_to_submit: true,
        credentials: { probe: [] },
        checks: [],
      };
    });
    mutateBuild.mockImplementation((_payload, callbacks) => {
      callbacks.onSuccess({ envId: "env-99", skipped: false });
    });

    const { result, rerender } = renderHook(() => usePanelBuild());

    await act(async () => {
      await result.current.runPreflight({
        provider: "github",
        repo: "acme/app",
      });
    });
    rerender();

    expect(mockTrackEvent).toHaveBeenCalledWith(
      Events.simulateBuildSourcePrepared,
      { status: "accepted", source_kind: "github" },
    );
    expect(mockTrackEvent).toHaveBeenCalledWith(
      Events.simulateBuildPreflightCompleted,
      {
        status: "passed",
        source_kind: "github",
        ready_to_submit: true,
        can_commit: true,
        has_blocking_check: false,
        reason_code: "ok",
      },
    );

    // An Insights topic waits for the environment that is built next.
    saveReturnToTopic({
      href: "/dashboard/insights/p1",
      name: "Track an order",
      environmentId: NEW_ENVIRONMENT,
      waits: true,
      filtered: false,
      units: "sessions",
    });
    await act(async () => {
      result.current.commitBuild();
    });

    expect(readReturnToTopic()?.environmentId).toBe("env-99");
    expect(mockTrackEvent).toHaveBeenCalledWith(Events.simulateBuildSubmitted, {
      status: "submitted",
      source_kind: "github",
      env_id: "env-99",
      parallelism: 1,
    });
  });

  it("tracks build submission failure class and http status", async () => {
    prepareImpl.mockResolvedValueOnce({
      draft: { provider: "github", parallelism: 1 },
      credentialValues: {},
    });
    mutatePreflight.mockImplementation(() => {
      preflightState.data = {
        ready_to_submit: true,
        credentials: { probe: [] },
        checks: [],
      };
    });
    mutateBuild.mockImplementation((_payload, callbacks) => {
      callbacks.onError({ response: { status: 502 } });
    });

    const { result, rerender } = renderHook(() => usePanelBuild());

    await act(async () => {
      await result.current.runPreflight({
        provider: "github",
        repo: "acme/app",
      });
    });
    rerender();
    await act(async () => {
      result.current.commitBuild();
    });

    expect(mockTrackEvent).toHaveBeenCalledWith(Events.simulateBuildSubmitted, {
      status: "failed",
      source_kind: "github",
      failure_class: "bad_gateway",
      http_status: 502,
    });
  });
});
