import { useEffect } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, userEvent } from "src/utils/test-utils";
import { functionCallTranscriptRows } from "src/api/simulate-environments/runDetail";
import TranscriptView from "../TranscriptView";
import useVoiceAudioStore, { VoiceAudioScope } from "../voiceAudioStore";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <div>{text}</div>,
}));

// A customer question, then two assistant turns with a tool call between.
const transcript = [
  {
    id: "a",
    role: "user",
    content: "Is my order on its way?",
    start_time_seconds: 0.5,
    end_time_seconds: 1.7,
  },
  {
    id: "b",
    role: "assistant",
    content: "I'm checking your order.",
    start_time_seconds: 2.5,
    end_time_seconds: 4.2,
  },
  {
    id: "c",
    role: "assistant",
    content: "It shipped today.",
    start_time_seconds: 4.5,
    end_time_seconds: 6.2,
  },
];

// One interleaved tool call anchored on turn "c"; cases override fields.
const row = (extra) => ({
  key: "lookup",
  spanId: "span-lookup",
  name: "lookup_order",
  mcp: false,
  failed: false,
  startMs: 3000,
  endMs: 4000,
  interleaved: true,
  anchorTurnId: "c",
  ...extra,
});

// React and MUI make up ids per mount; mask them and compare the rest exactly.
const markup = (container) =>
  container.innerHTML
    .replace(/:r[0-9a-z]+:/g, ":id:")
    .replace(/mui-\d+/g, "mui-id");

// Speech and tool names in document order.
const texts = () =>
  screen.getAllByText(/order|shipped|lookup_order/).map((el) => el.textContent);

// Each render gets a player of its own, so no audio state carries between
// tests.
const renderInScope = (ui) => render(<VoiceAudioScope>{ui}</VoiceAudioScope>);

describe("background activity in the transcript", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("renders the same with an empty activity list as with none (Voice Observability passes none)", () => {
    const without = markup(
      renderInScope(<TranscriptView transcript={transcript} />).container,
    );
    cleanup();
    const empty = markup(
      renderInScope(
        <TranscriptView
          transcript={transcript}
          activity={[]}
          onSelectActivity={vi.fn()}
        />,
      ).container,
    );

    expect(empty).toBe(without);
    expect(screen.queryAllByTestId("call-activity-row")).toHaveLength(0);
  });

  it("places a tool between the utterances around it, as a secondary row with its call time", () => {
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[row()]}
        onSelectActivity={vi.fn()}
      />,
    );

    expect(texts()).toEqual([
      "Is my order on its way?",
      "I'm checking your order.",
      "lookup_order",
      "It shipped today.",
    ]);
    const tool = screen.getByRole("button", {
      name: "View span lookup_order, tool call, from 0:03.0 to 0:04.0 after call start",
    });
    expect(tool).toHaveTextContent("Tool calllookup_order0:03.0–0:04.0");
  });

  it("keeps activity anchored on a function call drawn inside a group, above the group", () => {
    // Two function-call turns in a row draw as one group at the first; the
    // activity is anchored on the second, which has no row of its own.
    renderInScope(
      <TranscriptView
        transcript={[
          transcript[0],
          ...functionCallTranscriptRows([
            { id: "fc-1", name: "find_order", start_time_seconds: 2 },
            { id: "fc-2", name: "track_parcel", start_time_seconds: 2.2 },
          ]),
          transcript[2],
        ]}
        activity={[row({ name: "send_receipt", anchorTurnId: "fc-2" })]}
        onSelectActivity={vi.fn()}
      />,
    );

    const activity = screen.getByRole("button", {
      name: "View span send_receipt, tool call, from 0:03.0 to 0:04.0 after call start",
    });
    const [group] = screen.getAllByTestId("tool-call-row");
    expect(
      activity.compareDocumentPosition(group) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("puts trailing and ungroupable activity after the speech", () => {
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[
          // Interleaved with no anchor: after the last utterance.
          row({
            key: "late",
            spanId: "s-late",
            name: "send_sms",
            anchorTurnId: null,
            startMs: 6500,
            endMs: null,
          }),
          // Not interleaved and untimed: the separate group.
          row({
            key: "loose",
            spanId: "s-loose",
            name: "audit",
            interleaved: false,
            anchorTurnId: undefined,
            startMs: null,
            endMs: null,
          }),
        ]}
        onSelectActivity={vi.fn()}
      />,
    );

    const rows = screen.getAllByTestId("call-activity-row");
    expect(rows.map((el) => el.textContent)).toEqual([
      "Tool callsend_sms0:06.5",
      "Tool callauditTime not recorded",
    ]);
    expect(
      screen.getByRole("region", { name: "Background activity" }),
    ).toContainElement(rows[1]);
    // The last utterance comes before the trailing row.
    expect(
      rows[0].compareDocumentPosition(screen.getByText("It shipped today.")),
    ).toBe(Node.DOCUMENT_POSITION_PRECEDING);
  });

  it("selects the span without seeking the recording", async () => {
    const user = userEvent.setup();
    // A loaded stand-in player: the store seeks it through setTime.
    const setTime = vi.fn();
    const Player = () => {
      const setInstance = useVoiceAudioStore((s) => s.setInstance);
      useEffect(() => {
        setInstance({ multitrack: { setTime }, wavesurfers: [] });
      }, [setInstance]);
      return null;
    };
    const onSelectActivity = vi.fn();
    renderInScope(
      <>
        <Player />
        <TranscriptView
          transcript={transcript}
          activity={[row()]}
          onSelectActivity={onSelectActivity}
        />
      </>,
    );

    await user.click(screen.getByTestId("call-activity-row"));
    expect(onSelectActivity).toHaveBeenCalledExactlyOnceWith("span-lookup");
    expect(setTime).not.toHaveBeenCalled();

    // A spoken turn still seeks to its own start, as in Voice Observability.
    await user.click(screen.getByText("It shipped today."));
    expect(setTime).toHaveBeenCalledExactlyOnceWith(4.5);
  });

  it("keeps filters and search to speech", async () => {
    const user = userEvent.setup();
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[row()]}
        onSelectActivity={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: "Assistant" }));
    expect(screen.queryAllByTestId("call-activity-row")).toHaveLength(0);

    await user.click(screen.getByRole("button", { name: "All" }));
    expect(screen.getAllByTestId("call-activity-row")).toHaveLength(1);

    // Searching for the tool's name finds no speech and shows no tool row.
    await user.type(screen.getByPlaceholderText("Search transcript"), "lookup");
    expect(screen.queryAllByTestId("call-activity-row")).toHaveLength(0);
    expect(screen.getByText("No matching turns")).toBeInTheDocument();
  });

  it("keeps a row whose turn the list does not show, in the separate group", () => {
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[row({ anchorTurnId: "gone" })]}
        onSelectActivity={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("region", { name: "Background activity" }),
    ).toContainElement(screen.getByTestId("call-activity-row"));
  });

  it("says when a span began before the call it belongs to", () => {
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[
          row({
            interleaved: false,
            anchorTurnId: undefined,
            startMs: -2000,
            endMs: -1000,
          }),
          row({
            key: "x",
            spanId: "s-x",
            name: "warmup",
            interleaved: false,
            anchorTurnId: undefined,
            startMs: -500,
            endMs: 500,
          }),
        ]}
        onSelectActivity={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", {
        name: "View span lookup_order, tool call, from 0:02.0 before call start to 0:01.0 before call start",
      }),
    ).toHaveTextContent("Tool calllookup_order−0:02.0–−0:01.0");
    expect(
      screen.getByRole("button", {
        name: "View span warmup, tool call, from 0:00.5 before call start to 0:00.5 after call start",
      }),
    ).toHaveTextContent("Tool callwarmup−0:00.5–0:00.5");
  });

  it("labels MCP and failure only when the row says so", () => {
    renderInScope(
      <TranscriptView
        transcript={transcript}
        activity={[row({ mcp: true, failed: true })]}
        onSelectActivity={vi.fn()}
      />,
    );

    expect(
      screen.getByRole("button", {
        name: "View span lookup_order, mcp tool, failed, from 0:03.0 to 0:04.0 after call start",
      }),
    ).toHaveTextContent("MCP toollookup_orderFailed0:03.0–0:04.0");
  });
});
