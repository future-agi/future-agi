import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { act, render, screen, userEvent } from "src/utils/test-utils";

import VoiceLeftPanel from "../VoiceLeftPanel";
import useVoiceAudioStore, { VoiceAudioScope } from "../voiceAudioStore";

// The waveform player needs a real browser; the panel's layout is what's tested.
vi.mock("../VoiceAudioBridge", () => ({ default: () => null }));

// A simulate call with an execution id: the case that shows Checklist and Graph.
const data = {
  module: "simulate",
  call_execution_id: "call-1",
  id: "call-1",
  status: "completed",
  transcript: [],
};

describe("VoiceLeftPanel path tabs", () => {
  it("shows Checklist and Graph for a simulate call by default", () => {
    render(<VoiceLeftPanel data={data} />);
    expect(screen.getByText("Checklist")).toBeInTheDocument();
    expect(screen.getByText("Graph")).toBeInTheDocument();
  });

  it("hides them when the host asks", () => {
    render(<VoiceLeftPanel data={data} hidePathTabs />);
    expect(screen.getByText("Transcript")).toBeInTheDocument();
    expect(screen.queryByText("Checklist")).not.toBeInTheDocument();
    expect(screen.queryByText("Graph")).not.toBeInTheDocument();
  });
});

describe("VoiceLeftPanel recording without a transcript", () => {
  it("labels the recording and says there is no transcript", () => {
    render(<VoiceLeftPanel data={{ ...data, audio_url: "https://x/a.wav" }} />);
    expect(screen.getByText("Recording")).toBeInTheDocument();
    expect(
      screen.getByText("No transcript was recorded for this call."),
    ).toBeInTheDocument();
  });
});

// Stands for a panel the reader opened something in.
function Expandable() {
  const [open, setOpen] = useState(false);
  return (
    <button type="button" aria-pressed={open} onClick={() => setOpen(true)}>
      expand row
    </button>
  );
}

describe("VoiceLeftPanel extra tabs", () => {
  it("keeps a tab that asks for it mounted, hidden, while another tab shows", async () => {
    const user = userEvent.setup();
    render(
      <VoiceLeftPanel
        data={data}
        hidePathTabs
        extraTabs={[
          {
            label: "Participants",
            value: "workers",
            keepMounted: true,
            content: <Expandable />,
          },
        ]}
      />,
    );
    expect(screen.queryByRole("button", { name: "expand row" })).toBeNull();

    await user.click(screen.getByText("Participants"));
    await user.click(screen.getByRole("button", { name: "expand row" }));
    await user.click(screen.getByText("Transcript"));
    expect(screen.queryByRole("button", { name: "expand row" })).toBeNull();
    await user.click(screen.getByText("Participants"));

    expect(screen.getByRole("button", { name: "expand row" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
  });

  it("adds a host's tab after Transcript and shows its content when picked", async () => {
    const user = userEvent.setup();
    render(
      <VoiceLeftPanel
        data={data}
        hidePathTabs
        extraTabs={[
          {
            label: "Traces",
            value: "traces",
            content: <div data-testid="traces-content" />,
          },
        ]}
      />,
    );

    expect(screen.getByText("Transcript")).toBeInTheDocument();
    expect(screen.queryByTestId("traces-content")).not.toBeInTheDocument();

    await user.click(screen.getByText("Traces"));

    expect(screen.getByTestId("traces-content")).toBeInTheDocument();
  });

  it("follows a tab its host holds, and asks the host to change it", async () => {
    const user = userEvent.setup();
    const onTabChange = vi.fn();
    render(
      <VoiceLeftPanel
        data={data}
        hidePathTabs
        tab="traces"
        onTabChange={onTabChange}
        extraTabs={[
          {
            label: "Traces",
            value: "traces",
            content: <div data-testid="traces-content" />,
          },
        ]}
      />,
    );

    expect(screen.getByTestId("traces-content")).toBeInTheDocument();
    await user.click(screen.getByText("Transcript"));
    expect(onTabChange).toHaveBeenCalledWith("transcript");
    expect(screen.getByTestId("traces-content")).toBeInTheDocument();
  });

  it("has no extra tab when the host passes none", () => {
    render(<VoiceLeftPanel data={data} hidePathTabs />);
    expect(screen.queryByText("Traces")).not.toBeInTheDocument();
  });
});

describe("VoiceLeftPanel when the selected tab goes away", () => {
  it("falls back to the transcript instead of an empty pane", async () => {
    const user = userEvent.setup();
    const traces = {
      label: "Traces",
      value: "traces",
      content: <div data-testid="traces-content" />,
    };
    const { rerender } = render(
      <VoiceLeftPanel data={data} hidePathTabs extraTabs={[traces]} />,
    );
    await user.click(screen.getByText("Traces"));
    expect(screen.getByTestId("traces-content")).toBeInTheDocument();

    rerender(<VoiceLeftPanel data={data} hidePathTabs extraTabs={[]} />);

    expect(screen.queryByText("Traces")).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Transcript" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
  });
});

describe("VoiceLeftPanel queued seek cleanup on drawer close", () => {
  it("clears a queued seek when unmounted so reopening the same call does not seek", () => {
    let storeState;
    const Probe = () => {
      storeState = useVoiceAudioStore((s) => s);
      return null;
    };

    const { rerender } = render(
      <VoiceAudioScope>
        <Probe />
        <VoiceLeftPanel data={data} />
      </VoiceAudioScope>,
    );

    act(() => {
      storeState.setCallId(data.id);
      storeState.seekTo(14);
    });
    expect(storeState.pendingSeek).toEqual({ time: 14, callId: data.id });

    // Closing the drawer unmounts VoiceLeftPanel.
    rerender(
      <VoiceAudioScope>
        <Probe />
      </VoiceAudioScope>,
    );
    expect(storeState.pendingSeek).toBeNull();

    // Reopening on the same call and hydrating a player must not invoke setTime.
    rerender(
      <VoiceAudioScope>
        <Probe />
        <VoiceLeftPanel data={data} />
      </VoiceAudioScope>,
    );
    const player = { setTime: vi.fn() };
    act(() => {
      storeState.setCallId(data.id);
      storeState.setInstance({ multitrack: player, wavesurfers: [] });
    });
    expect(player.setTime).not.toHaveBeenCalled();
  });
});
