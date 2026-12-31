import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn() } };
});
// The players draw waveforms; here they only have to get the right recording.
vi.mock("../AudioPlayerCustom", () => ({
  default: () => null,
  // eslint-disable-next-line react/prop-types
  StereoMultiTrackPlayer: ({ recordings: { stereo, combined } }) => (
    <p>{`Playing ${stereo || combined}`}</p>
  ),
}));

const { default: axios } = await import("src/utils/axios");
const { default: BaseLineVsReplay } = await import(
  "../BasLineCompare/BaseLineVsReplay"
);
const { default: ChatCompareView } = await import(
  "src/components/ChatDetailDrawerV2/Compare/ChatCompareView"
);

// GET /simulate/call-executions/{id}/session-comparison/ as the server sends it.
const comparison = (extra = {}) => ({
  data: {
    status: true,
    result: {
      comparison_metrics: [
        {
          metric: "turn_count",
          value: 6,
          percentage_change: 50,
          change: 2,
        },
        {
          metric: "tools_count",
          value: 1,
          percentage_change: null,
          change: 1,
        },
      ],
      comparison_transcripts: {
        base_session_transcripts: [
          { role: "user", messages: ["Where is my refund?"] },
          { role: "assistant", messages: ["It was sent on Monday."] },
        ],
        comparison_call_transcripts: [
          { role: "user", messages: ["Refund status, please"] },
          { role: "assistant", messages: ["It was sent on Friday."] },
        ],
      },
      ...extra,
    },
  },
});

const show = (ui) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      {ui}
    </QueryClientProvider>,
  );

const VOICE_CALL = {
  id: "call-1",
  scenario: "Refund",
  session_id: "trace-1",
  simulation_call_type: "voice",
  scenario_columns: {},
};

beforeEach(() => {
  axios.get.mockReset();
});

describe("a voice call against its baseline", () => {
  it("shows both transcripts, both recordings and the changes", async () => {
    axios.get.mockResolvedValue(
      comparison({
        comparison_recordings: {
          baseline: { stereo: "https://files.test/baseline.wav" },
          simulated: { mono_combined: "https://files.test/simulated.wav" },
        },
      }),
    );
    show(<BaseLineVsReplay rowData={VOICE_CALL} />);

    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    expect(screen.getByText("It was sent on Friday.")).toBeInTheDocument();
    expect(
      screen.getByText("Playing https://files.test/baseline.wav"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Playing https://files.test/simulated.wav"),
    ).toBeInTheDocument();
    expect(screen.getByText(/\+2 \(\+50%\)/)).toBeInTheDocument();
  });

  it("says why there is nothing to compare, and offers no retry for it", async () => {
    axios.get.mockRejectedValue({
      statusCode: 400,
      status: false,
      result: "Comparison is only available for replay sessions",
    });
    show(<BaseLineVsReplay rowData={VOICE_CALL} />);

    expect(
      await screen.findByText(
        "Comparison is only available for replay sessions",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.queryByText("Conversation Comparison")).toBeNull();
  });
});

describe("a chat against its baseline", () => {
  const chat = { ...VOICE_CALL, simulation_call_type: "text" };

  it("shows both transcripts and the changes", async () => {
    axios.get.mockResolvedValue(comparison());
    show(<ChatCompareView data={chat} onBack={vi.fn()} />);

    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    expect(screen.getByText("It was sent on Friday.")).toBeInTheDocument();
    expect(screen.getByText(/\+2 \(\+50%\)/)).toBeInTheDocument();
  });

  it("offers a retry when the comparison could not be read", async () => {
    axios.get.mockRejectedValueOnce({ statusCode: 500, result: "boom" });
    show(<ChatCompareView data={chat} onBack={vi.fn()} />);
    const retry = await screen.findByRole("button", { name: "Retry" });
    expect(screen.queryByText("boom")).toBeNull();

    axios.get.mockResolvedValue(comparison());
    fireEvent.click(retry);
    await waitFor(() =>
      expect(screen.getByText("Where is my refund?")).toBeInTheDocument(),
    );
  });
});
