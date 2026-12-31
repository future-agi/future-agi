import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render as baseRender,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { HARNESS_CATALOGUE_KEY } from "src/api/harness/releases";

const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: (...args) => axiosPost(...args),
  },
}));

const { default: UpstreamPrepareAction } = await import(
  "../UpstreamPrepareAction"
);

const TIER2_ENTRY = {
  entry_key: "hub:upstream/nemo-pull-through",
  name: "NeMo Pull-Through Bench",
  hub_ref: "@upstream/nemo-pull-through",
  hub_handle: "upstream",
  hub_name: "nemo-pull-through",
  hub_version: "1.0.0",
  upstream_ecosystem: "nemo_gym",
  upstream_tier: 2,
  upstream_state: "pointer",
  byo_only: false,
  can_prepare: true,
  upstream_byo_cli_command: null,
  upstream_url:
    "https://github.com/nvidia-nemo/gym-env/tree/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  license_spdx: "Apache-2.0",
};

const TIER3_ENTRY = {
  entry_key: "hub:upstream/verifiers-byo",
  name: "Verifiers BYO",
  hub_ref: "@upstream/verifiers-byo",
  hub_handle: "upstream",
  hub_name: "verifiers-byo",
  hub_version: "1.0.0",
  upstream_ecosystem: "verifiers",
  upstream_tier: 3,
  upstream_state: "pointer",
  byo_only: true,
  can_prepare: false,
  upstream_byo_cli_command:
    "alk env import hf://datasets/research-org/nc-env@bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb --accept-license CC-BY-NC-4.0",
  upstream_url:
    "https://huggingface.co/datasets/research-org/nc-env/tree/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  license_spdx: "CC-BY-NC-4.0",
};

const renderWithClient = (ui, existingClient = null) => {
  const client =
    existingClient ||
    new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const rendered = baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
  return { ...rendered, client, invalidateSpy };
};

const flushQuery = async () => {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await vi.advanceTimersByTimeAsync(1);
    await Promise.resolve();
  });
};

beforeEach(() => {
  axiosGet.mockReset();
  axiosPost.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("UpstreamPrepareAction", () => {
  it("returns null when entry is neither preparable nor BYO-only", () => {
    const { container } = renderWithClient(
      <UpstreamPrepareAction
        entry={{
          entry_key: "release:retail",
          name: "Retail",
          can_prepare: false,
          byo_only: false,
        }}
      />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("remounting with upstream_state=materializing immediately hydrates progress and polls GET (never POST)", async () => {
    vi.useFakeTimers();
    const onPrepared = vi.fn();
    axiosGet
      .mockResolvedValueOnce({
        data: { status: "materializing", poll_after_seconds: 4 },
      })
      .mockResolvedValueOnce({
        data: { status: "certifying", poll_after_seconds: 4 },
      })
      .mockResolvedValueOnce({
        data: {
          status: "sealed",
          ref: "@upstream/nemo-pull-through",
          version: "1.0.0",
        },
      });

    const { invalidateSpy } = renderWithClient(
      <UpstreamPrepareAction
        entry={{
          ...TIER2_ENTRY,
          upstream_state: "materializing",
          acquisition: {
            kind: "upstream_prepare",
            id: "pin-1",
            state: "materializing",
            stale: false,
            poll_after_seconds: 4,
          },
        }}
        onPrepared={onPrepared}
      />,
    );

    expect(screen.getByTestId("upstream-prepare-progress")).toHaveTextContent(
      /Importing & building package/i,
    );
    expect(screen.getByTestId("upstream-prepare-button")).toHaveTextContent(
      "Importing…",
    );
    expect(screen.getByTestId("upstream-prepare-button")).toBeDisabled();
    expect(axiosPost).not.toHaveBeenCalled();

    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(axiosGet).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/upstream/nemo-pull-through/prepare/",
      { params: { version: "1.0.0" } },
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(2);
    expect(axiosPost).not.toHaveBeenCalled();
    expect(screen.getByTestId("upstream-prepare-progress")).toHaveTextContent(
      /Running certification checks/i,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(3);
    expect(axiosPost).not.toHaveBeenCalled();
    expect(screen.getByTestId("upstream-prepare-sealed")).toHaveTextContent(
      /sealed and ready/i,
    );
    expect(onPrepared).toHaveBeenCalledWith(
      expect.objectContaining({ status: "sealed" }),
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: HARNESS_CATALOGUE_KEY,
    });
  });

  it("calls POST once on click, polls GET through materializing -> certifying -> sealed, and invalidates catalogue + prepare status", async () => {
    vi.useFakeTimers();
    const onPrepared = vi.fn();
    axiosPost.mockResolvedValueOnce({
      data: { status: "materializing", poll_after_seconds: 4 },
    });
    axiosGet
      .mockResolvedValueOnce({
        data: { status: "certifying", poll_after_seconds: 4 },
      })
      .mockResolvedValueOnce({
        data: {
          status: "sealed",
          ref: "@upstream/nemo-pull-through",
          version: "1.0.0",
        },
      });

    const { invalidateSpy } = renderWithClient(
      <UpstreamPrepareAction
        entry={TIER2_ENTRY}
        onPrepared={onPrepared}
        pollIntervalMs={4000}
      />,
    );

    expect(screen.getByTestId("upstream-tier-badge")).toHaveTextContent(
      "Tier 2 · Pull-through",
    );
    expect(screen.getByText("NeMo Gym")).toBeInTheDocument();
    expect(screen.getByTestId("upstream-prepare-button")).toHaveTextContent(
      "Import to Platform",
    );

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await flushQuery();
    await flushQuery();

    expect(axiosPost).toHaveBeenCalledTimes(1);
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/upstream/nemo-pull-through/prepare/",
      { version: "1.0.0" },
    );
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: HARNESS_CATALOGUE_KEY,
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["env-hub-prepare", "upstream", "nemo-pull-through"],
    });
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("upstream-prepare-progress")).toHaveTextContent(
      /Running certification checks/i,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    await flushQuery();
    // POST must NEVER be called again during polling.
    expect(axiosPost).toHaveBeenCalledTimes(1);
    expect(axiosGet).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("upstream-prepare-sealed")).toHaveTextContent(
      /sealed and ready/i,
    );
    expect(onPrepared).toHaveBeenCalledWith(
      expect.objectContaining({ status: "sealed" }),
    );
  });

  it("cleans up polling cleanly on unmount so no further requests fire", async () => {
    vi.useFakeTimers();
    axiosGet.mockResolvedValue({
      data: { status: "materializing", poll_after_seconds: 4 },
    });

    const { unmount } = renderWithClient(
      <UpstreamPrepareAction
        entry={{ ...TIER2_ENTRY, upstream_state: "materializing" }}
        pollIntervalMs={4000}
      />,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(axiosGet).toHaveBeenCalledTimes(1);

    unmount();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(12000);
    });
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it("respects server poll_after_seconds clamped safely to [2, 30] seconds on GET polling", async () => {
    vi.useFakeTimers();
    axiosGet
      .mockResolvedValueOnce({
        data: { status: "materializing", poll_after_seconds: 10 },
      })
      .mockResolvedValueOnce({
        data: { status: "certifying", poll_after_seconds: 0.5 },
      })
      .mockResolvedValueOnce({
        data: { status: "certifying", poll_after_seconds: 120 },
      })
      .mockResolvedValueOnce({
        data: { status: "sealed", ref: "@upstream/nemo-pull-through" },
      });

    renderWithClient(
      <UpstreamPrepareAction
        entry={{ ...TIER2_ENTRY, upstream_state: "materializing" }}
      />,
    );

    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(1);

    // 10s requested -> should not fire at 9s, should fire at 10s
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000);
    });
    expect(axiosGet).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(2);

    // 0.5s requested -> clamped up to 2s minimum
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(axiosGet).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(3);

    // 120s requested -> clamped down to 30s maximum
    await act(async () => {
      await vi.advanceTimersByTimeAsync(29000);
    });
    expect(axiosGet).toHaveBeenCalledTimes(3);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(4);
    expect(axiosPost).not.toHaveBeenCalled();
    expect(screen.getByTestId("upstream-prepare-sealed")).toBeInTheDocument();
  });

  it("renders failed state with error_message and explicit Retry button that calls POST once", async () => {
    axiosPost.mockResolvedValueOnce({
      data: { status: "sealed", ref: "@upstream/nemo-pull-through" },
    });

    renderWithClient(
      <UpstreamPrepareAction
        entry={{
          ...TIER2_ENTRY,
          upstream_state: "failed",
          acquisition: {
            kind: "upstream_prepare",
            id: "pin-1",
            state: "failed",
            error_code: "BUILD_ERROR",
            error_message: "Dependency installation failed in sandbox.",
            stale: false,
          },
        }}
      />,
    );

    expect(screen.getByTestId("upstream-prepare-error")).toHaveTextContent(
      "Dependency installation failed in sandbox.",
    );
    expect(screen.queryByTestId("upstream-prepare-progress")).toBeNull();
    const retryBtn = screen.getByTestId("upstream-prepare-button");
    expect(retryBtn).toHaveTextContent("Retry import");
    expect(retryBtn).toBeEnabled();
    expect(axiosGet).not.toHaveBeenCalled();
    expect(axiosPost).not.toHaveBeenCalled();

    fireEvent.click(retryBtn);
    await waitFor(() =>
      expect(screen.getByTestId("upstream-prepare-sealed")).toBeInTheDocument(),
    );
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it("stops polling and offers Retry when GET status reports failed or stale", async () => {
    vi.useFakeTimers();
    axiosGet.mockResolvedValueOnce({
      data: {
        status: "materializing",
        stale: true,
        poll_after_seconds: 4,
      },
    });

    renderWithClient(
      <UpstreamPrepareAction
        entry={{ ...TIER2_ENTRY, upstream_state: "materializing" }}
      />,
    );

    await flushQuery();
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("upstream-prepare-stale")).toHaveTextContent(
      /Taking longer than usual — click Retry import to check or restart/i,
    );
    expect(screen.getByTestId("upstream-prepare-button")).toHaveTextContent(
      "Retry import",
    );
    expect(screen.getByTestId("upstream-prepare-button")).toBeEnabled();

    // Must not keep polling once stale.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(16000);
    });
    expect(axiosGet).toHaveBeenCalledTimes(1);
    expect(axiosPost).not.toHaveBeenCalled();
  });

  it.each([
    [
      "409 BYO_ONLY",
      {
        response: {
          status: 409,
          data: {
            code: "BYO_ONLY",
            message: "Restricted license requires local ALK import.",
            cli_command: "alk env import hf://datasets/org/repo@sha",
          },
        },
      },
      /Restricted license requires local ALK import/i,
      "alk env import hf://datasets/org/repo@sha",
    ],
    [
      "410 UPSTREAM_GONE",
      {
        response: {
          status: 410,
          data: {
            code: "UPSTREAM_GONE",
            message: "Upstream repository was deleted.",
          },
        },
      },
      /Upstream repository was deleted/i,
      null,
    ],
    [
      "422 NOT_CERTIFIABLE",
      {
        response: {
          status: 422,
          data: {
            code: "NOT_CERTIFIABLE",
            message: "Certification failed for upstream bundle.",
          },
        },
      },
      /Certification failed for upstream bundle/i,
      null,
    ],
    [
      "network error",
      new Error("Network Error"),
      /Network Error/i,
      null,
    ],
  ])(
    "handles %s cleanly and stops polling",
    async (_label, errorObj, expectedMessage, expectedCli) => {
      axiosPost.mockRejectedValueOnce(errorObj);
      renderWithClient(
        <UpstreamPrepareAction entry={TIER2_ENTRY} pollIntervalMs={50} />,
      );

      fireEvent.click(screen.getByTestId("upstream-prepare-button"));

      const alert = await screen.findByTestId("upstream-prepare-error");
      expect(alert).toHaveTextContent(expectedMessage);
      if (expectedCli) {
        expect(screen.getByTestId("upstream-byo-cli-command")).toHaveTextContent(
          expectedCli,
        );
      }
      expect(screen.queryByTestId("upstream-prepare-progress")).toBeNull();
      expect(axiosGet).not.toHaveBeenCalled();
    },
  );

  it("renders Tier 3 BYO zero-storage badge, copyable CLI command, and upstream link", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    renderWithClient(<UpstreamPrepareAction entry={TIER3_ENTRY} />);

    expect(screen.getByTestId("upstream-byo-section")).toBeInTheDocument();
    expect(screen.getByTestId("upstream-tier-badge")).toHaveTextContent(
      "Tier 3 · BYO (Zero Server Storage)",
    );
    expect(screen.getByText(/stores zero bytes/i)).toBeInTheDocument();
    expect(screen.getByTestId("upstream-byo-cli-command")).toHaveTextContent(
      TIER3_ENTRY.upstream_byo_cli_command,
    );

    const copyBtn = screen.getByTestId("upstream-byo-copy-button");
    fireEvent.click(copyBtn);
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        TIER3_ENTRY.upstream_byo_cli_command,
      ),
    );
    expect(copyBtn).toHaveTextContent("Copied");

    const sourceLink = screen.getByRole("link", {
      name: /View upstream source/i,
    });
    expect(sourceLink).toHaveAttribute("href", TIER3_ENTRY.upstream_url);
    expect(sourceLink).toHaveAttribute("target", "_blank");
  });

  it("disables Prepare button when canEdit is false", () => {
    renderWithClient(
      <UpstreamPrepareAction entry={TIER2_ENTRY} canEdit={false} />,
    );
    expect(screen.getByTestId("upstream-prepare-button")).toBeDisabled();
  });
});
