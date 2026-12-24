import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import { useVoiceCallDetail } from "src/sections/agents/helper";
import VoiceEvalPanel from "../VoiceEvalPanel";

// The evaluator reasoning stays visible when the call has no evidence, and a
// failed call-detail request reads as an error with Retry, not as no evidence.

vi.mock("src/sections/agents/helper", async (importOriginal) => ({
  ...(await importOriginal()),
  useVoiceCallDetail: vi.fn(),
}));

const FAILING_CALL_ID = "synthetic-failing-call";
const WORKING_CALL_ID = "synthetic-working-call";
const REASON = "Call never connected";
const NO_EVIDENCE = "No voice evidence found for this call.";
const LOAD_ERROR = "Couldn't load the call details";
const COLUMN_ERROR = "Couldn't load this call";

class FakeAudio {
  constructor(src) {
    this.src = src;
    this.paused = true;
    this.currentTime = 0;
    this.duration = Number.NaN;
  }

  addEventListener() {}

  removeEventListener() {}

  play() {
    this.paused = false;
    return Promise.resolve();
  }

  pause() {
    this.paused = true;
  }
}

const trace = {
  id: FAILING_CALL_ID,
  evidence: { judge_reason: REASON, score: 0 },
};

const loaded = {
  data: {
    recording_url: "https://example.test/a.wav",
    duration_seconds: 30,
    transcript: [{ role: "user", content: "Hello there" }],
  },
  isLoading: false,
  isError: false,
};

function mockCalls(byTrace) {
  useVoiceCallDetail.mockImplementation(
    (traceId) =>
      byTrace[traceId] ?? { data: undefined, isLoading: false, isError: false },
  );
}

beforeEach(() => {
  vi.stubGlobal("Audio", FakeAudio);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("VoiceEvalPanel evidence states", () => {
  it("shows the evaluator reasoning when the call has no evidence", () => {
    mockCalls({
      [FAILING_CALL_ID]: {
        data: { messages: [], transcript: [], recording_url: null },
        isLoading: false,
        isError: false,
      },
    });
    render(<VoiceEvalPanel trace={trace} />);

    expect(screen.getByText(NO_EVIDENCE)).toBeInTheDocument();
    expect(screen.getByText("Evaluator reasoning")).toBeInTheDocument();
    expect(screen.getByText(REASON)).toBeInTheDocument();
  });

  it("shows a failed detail request as an error with Retry", async () => {
    const refetch = vi.fn();
    mockCalls({
      [FAILING_CALL_ID]: {
        data: undefined,
        isLoading: false,
        isError: true,
        refetch,
      },
    });
    const user = userEvent.setup();
    render(<VoiceEvalPanel trace={trace} />);

    expect(screen.queryByText(NO_EVIDENCE)).not.toBeInTheDocument();
    expect(screen.getByText(LOAD_ERROR)).toBeInTheDocument();
    expect(screen.getByText(REASON)).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("keeps cached evidence when a background refetch fails", () => {
    mockCalls({
      [FAILING_CALL_ID]: { ...loaded, isError: true, refetch: vi.fn() },
    });
    render(<VoiceEvalPanel trace={trace} />);

    expect(screen.getByText("Hello there")).toBeInTheDocument();
    expect(screen.queryByText(LOAD_ERROR)).not.toBeInTheDocument();
    expect(screen.queryByText(NO_EVIDENCE)).not.toBeInTheDocument();
  });

  it("shows an error with Retry in the working column when its call fails", async () => {
    const failingRefetch = vi.fn();
    const workingRefetch = vi.fn();
    mockCalls({
      [FAILING_CALL_ID]: { ...loaded, refetch: failingRefetch },
      [WORKING_CALL_ID]: {
        data: undefined,
        isLoading: false,
        isError: true,
        refetch: workingRefetch,
      },
    });
    const user = userEvent.setup();
    render(<VoiceEvalPanel trace={trace} successTraceId={WORKING_CALL_ID} />);

    await user.click(
      screen.getByRole("button", { name: "Compare with passing" }),
    );

    expect(screen.getByText(COLUMN_ERROR)).toBeInTheDocument();
    expect(
      screen.queryByText("No recording available — transcript only."),
    ).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(workingRefetch).toHaveBeenCalledTimes(1);
    expect(failingRefetch).not.toHaveBeenCalled();
  });

  it("keeps the working column's cached call when its refetch fails", async () => {
    mockCalls({
      [FAILING_CALL_ID]: loaded,
      [WORKING_CALL_ID]: {
        data: {
          recording_url: null,
          transcript: [{ role: "agent", content: "Working call line" }],
        },
        isLoading: false,
        isError: true,
        refetch: vi.fn(),
      },
    });
    const user = userEvent.setup();
    render(<VoiceEvalPanel trace={trace} successTraceId={WORKING_CALL_ID} />);

    await user.click(
      screen.getByRole("button", { name: "Compare with passing" }),
    );

    expect(screen.getByText("Working call line")).toBeInTheDocument();
    expect(screen.queryByText(COLUMN_ERROR)).not.toBeInTheDocument();
  });
});
