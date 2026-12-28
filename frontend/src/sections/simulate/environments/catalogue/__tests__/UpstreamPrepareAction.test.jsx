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

const axiosPost = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: {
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

const renderWithClient = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const rendered = baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
  return { ...rendered, client, invalidateSpy };
};

beforeEach(() => {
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

  it("polls /prepare/ through 202 materializing -> certifying -> 200 sealed and invalidates catalogue", async () => {
    vi.useFakeTimers();
    const onPrepared = vi.fn();
    axiosPost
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
        entry={TIER2_ENTRY}
        onPrepared={onPrepared}
        pollIntervalMs={4000}
      />,
    );

    expect(screen.getByTestId("upstream-tier-badge")).toHaveTextContent(
      "Tier 2 · Pull-through",
    );
    expect(screen.getByText("NeMo Gym")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(axiosPost).toHaveBeenCalledTimes(1);
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/upstream/nemo-pull-through/prepare/",
      { version: "1.0.0" },
    );
    expect(screen.getByTestId("upstream-prepare-progress")).toHaveTextContent(
      /Materializing upstream environment/i,
    );
    expect(invalidateSpy).not.toHaveBeenCalled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("upstream-prepare-progress")).toHaveTextContent(
      /Certifying environment package/i,
    );

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(3);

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

  it("cleans up polling timers cleanly on unmount so no further requests fire", async () => {
    vi.useFakeTimers();
    axiosPost.mockResolvedValue({
      data: { status: "materializing", poll_after_seconds: 4 },
    });

    const { unmount } = renderWithClient(
      <UpstreamPrepareAction entry={TIER2_ENTRY} pollIntervalMs={4000} />,
    );

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);

    unmount();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(12000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);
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

  it("respects server poll_after_seconds clamped safely to [2, 30] seconds", async () => {
    vi.useFakeTimers();
    axiosPost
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

    renderWithClient(<UpstreamPrepareAction entry={TIER2_ENTRY} />);

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);

    // 10s requested -> should not fire at 9s, should fire at 10s
    await act(async () => {
      await vi.advanceTimersByTimeAsync(9000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(2);

    // 0.5s requested -> clamped up to 2s minimum
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(axiosPost).toHaveBeenCalledTimes(2);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    expect(axiosPost).toHaveBeenCalledTimes(3);

    // 120s requested -> clamped down to 30s maximum
    await act(async () => {
      await vi.advanceTimersByTimeAsync(29000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(3);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(4);
    expect(screen.getByTestId("upstream-prepare-sealed")).toBeInTheDocument();
  });

  it("treats unexpected non-sealed status as a terminal error and stops polling", async () => {
    vi.useFakeTimers();
    axiosPost.mockResolvedValueOnce({
      data: { status: "failed" },
    });

    renderWithClient(<UpstreamPrepareAction entry={TIER2_ENTRY} />);

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(axiosPost).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("upstream-prepare-error")).toHaveTextContent(
      /Unexpected preparation status "failed"/i,
    );
    expect(screen.queryByTestId("upstream-prepare-progress")).toBeNull();
    expect(screen.getByTestId("upstream-prepare-button")).toBeEnabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);
  });

  it("stops polling cleanly after MAX_POLL_ATTEMPTS (90) and shows a retryable timeout message", async () => {
    vi.useFakeTimers();
    axiosPost.mockResolvedValue({
      data: { status: "materializing", poll_after_seconds: 2 },
    });

    renderWithClient(<UpstreamPrepareAction entry={TIER2_ENTRY} />);

    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(axiosPost).toHaveBeenCalledTimes(1);

    for (let i = 1; i < 90; i += 1) {
      // eslint-disable-next-line no-await-in-loop
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
    }

    expect(axiosPost).toHaveBeenCalledTimes(90);
    expect(screen.getByTestId("upstream-prepare-error")).toHaveTextContent(
      /Still preparing — click Retry to check status/i,
    );
    expect(screen.queryByTestId("upstream-prepare-progress")).toBeNull();
    expect(screen.getByTestId("upstream-prepare-button")).toHaveTextContent(
      "Retry",
    );
    expect(screen.getByTestId("upstream-prepare-button")).toBeEnabled();

    // Advancing further must NOT schedule additional polls
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30000);
    });
    expect(axiosPost).toHaveBeenCalledTimes(90);

    // Clicking Retry starts a fresh poll and completes when sealed
    axiosPost.mockResolvedValueOnce({
      data: { status: "sealed", ref: "@upstream/nemo-pull-through" },
    });
    fireEvent.click(screen.getByTestId("upstream-prepare-button"));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(axiosPost).toHaveBeenCalledTimes(91);
    expect(screen.getByTestId("upstream-prepare-sealed")).toBeInTheDocument();
  });
});
