import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, within } from "src/utils/test-utils";
import { functionCallTranscriptRows } from "src/api/simulate-environments/runDetail";
import TranscriptView from "../TranscriptView";

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => <div>{text}</div>,
}));

const call = {
  id: "lookup-1",
  name: "geocode_address",
  arguments: { query: "SFO Airport", market: "US-SF" },
  result: { candidates: [{ city: "San Francisco", confidence: 0.8 }] },
  duration_ms: 309,
  start_time_seconds: 7,
  end_time_seconds: 7.309,
};

const showTranscript = (calls = [call]) => {
  const transcript = [
    { id: "speech-1", speaker_role: "user", content: "Hello there" },
    ...functionCallTranscriptRows(calls),
  ];
  return render(<TranscriptView transcript={transcript} />);
};

describe("function calls in voice transcripts", () => {
  beforeEach(() => {
    Element.prototype.scrollIntoView = vi.fn();
  });

  it("shows a call as one line: time, tool, key argument and result", async () => {
    showTranscript();
    const row = screen.getByTestId("tool-call-row");
    expect(row).toHaveTextContent("0:07");
    expect(row).toHaveTextContent("geocode_address");
    expect(row).toHaveTextContent('"SFO Airport"');
    expect(row).toHaveTextContent("candidates · 1");
    expect(screen.queryByText(/→ args:/)).toBeNull();
    expect(screen.getByText("Hello there")).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: /geocode_address/ }),
    );
    expect(screen.getByText("Arguments")).toBeInTheDocument();
    expect(screen.getByText("market")).toBeInTheDocument();
    expect(screen.getByText("US-SF")).toBeInTheDocument();
    expect(screen.getByText("309ms")).toBeInTheDocument();
  });

  it("keeps per-turn annotate inside a group", async () => {
    const onAnnotate = vi.fn();
    const transcript = [
      { id: "speech-1", speaker_role: "user", content: "Hello there" },
      ...functionCallTranscriptRows([
        call,
        {
          ...call,
          id: "lookup-2",
          name: "book_ride",
          start_time_seconds: 12,
          end_time_seconds: 12.3,
        },
      ]),
    ];
    render(<TranscriptView transcript={transcript} onAnnotate={onAnnotate} />);
    await userEvent.click(
      within(screen.getAllByTestId("tool-call-row")[1]).getAllByRole(
        "button",
      )[0],
    );
    await userEvent.click(
      within(screen.getAllByTestId("tool-call-row")[1]).getByRole("button", {
        name: "Annotate turn",
      }),
    );
    expect(onAnnotate).toHaveBeenCalledWith(
      expect.objectContaining({ role: "tool" }),
    );
  });

  it("folds a run of calls into one group that opens on click", async () => {
    showTranscript(
      ["a", "b", "c", "d"].map((id, i) => ({
        ...call,
        id,
        name: i === 3 ? "book_ride" : "geocode_address",
        start_time_seconds: 7 + i,
      })),
    );
    const group = screen.getByRole("button", { name: /4 tool calls/ });
    expect(group).toHaveTextContent("geocode_address ×3 · book_ride");
    expect(group).toHaveTextContent("0:07–0:10");
    expect(screen.queryByTestId("tool-call-row")).toBeNull();
    await userEvent.click(group);
    expect(screen.getAllByTestId("tool-call-row")).toHaveLength(4);
  });

  it("opens a group with a failed call and marks it", () => {
    showTranscript(
      ["a", "b", "c", "d"].map((id, i) => ({
        ...call,
        id,
        ...(i === 2 && { result: null, error: "timeout after 10s" }),
      })),
    );
    expect(screen.getByText("1 failed")).toBeInTheDocument();
    expect(screen.getAllByTestId("tool-call-row")).toHaveLength(4);
    expect(screen.getByText("Failed")).toBeInTheDocument();
  });

  it("keeps calls searchable and copyable", async () => {
    const user = userEvent.setup();
    showTranscript();
    await user.type(screen.getByPlaceholderText("Search transcript"), "SFO");
    expect(screen.queryByText("Hello there")).not.toBeInTheDocument();
    expect(screen.getAllByText("SFO")[0].tagName).toBe("MARK");
    expect(screen.getByText("Arguments")).toBeInTheDocument();
    const copy = vi.spyOn(navigator.clipboard, "writeText");
    await user.click(screen.getByRole("button", { name: "Copy call" }));
    expect(copy).toHaveBeenCalledWith(expect.stringContaining('"SFO Airport"'));
  });

  it("preserves false/zero results and omits unavailable timing", async () => {
    showTranscript([
      { id: "a", name: "check", arguments: {}, result: false },
      { id: "b", function: { name: "count", arguments: "{}" }, output: 0 },
    ]);
    const rows = screen.getAllByTestId("tool-call-row");
    expect(rows[0]).toHaveTextContent(/^check\s*false$/);
    expect(rows[1]).toHaveTextContent(/^count\s*0$/);
  });

  it("shows tool strings literally instead of interpreting them as markdown", async () => {
    showTranscript([{ name: "read", result: "**raw** <script>text</script>" }]);
    await userEvent.click(screen.getByRole("button", { name: /read/ }));
    expect(
      screen.getAllByText("**raw** <script>text</script>").length,
    ).toBeGreaterThan(0);
    expect(document.querySelector("script")).toBeNull();
  });
});

const plainCall = [
  { id: "1", speaker_role: "user", content: "One ride please", duration: 2 },
  { id: "2", speaker_role: "assistant", content: "Booked", duration: 1 },
];

const withCallActors = [
  ...plainCall,
  {
    id: "3",
    speaker_role: "actor",
    speaker_name: "Rowan",
    actor_role: "roommate",
    channel: "audio_mix",
    content: "Make it two",
    duration: 1,
  },
  {
    id: "4",
    speaker_role: "actor",
    speaker_name: "Sam",
    actor_role: "son",
    channel: "audio_handoff",
    content: "Hi, this is Sam",
    duration: 1,
  },
];

// Dana acts only in the world and never joins the call.
const PARTICIPANTS = [
  { id: "roommate", name: "Rowan", role: "roommate", channel: "audio_mix" },
  { id: "son", name: "Sam", role: "son", channel: "audio_handoff" },
  { id: "dana", name: "Dana", role: "approver", channel: null },
];

const chipLabels = () =>
  screen
    .getAllByRole("button")
    .map((b) => b.textContent)
    .filter((t) => ["All", "Assistant", "Customer", "Others"].includes(t));

describe("actors in voice transcripts", () => {
  it("names each actor with their role and how they were heard", () => {
    render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
      />,
    );
    expect(screen.getAllByText("Rowan · roommate").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Sam · son").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Heard nearby").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Takes the phone").length).toBeGreaterThan(0);
    expect(screen.getByText(/^Others \d+%$/)).toBeInTheDocument();
  });

  it("names an actor, not their raw role, on the speaker timeline", () => {
    render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
      />,
    );
    expect(
      screen.getByLabelText(/^Rowan · roommate · \d+:\d{2}$/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText(/^actor/)).toBeNull();
  });

  it("lists who was on the call, customer first and the agent last", () => {
    render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
        customerName="Maya"
      />,
    );
    expect(screen.getByText("On the call:")).toBeInTheDocument();
    // Dana acts in the world, so she is not on the call.
    expect(screen.queryByText(/Dana/)).toBeNull();
    expect(screen.getByText("Maya · Customer")).toBeInTheDocument();
    // Each actor shows once in the line and once on their turn.
    expect(screen.getAllByText("Rowan · roommate")).toHaveLength(2);
    expect(screen.getAllByText("Sam · son")).toHaveLength(2);
  });

  it("lists no customer when the server says none took part", () => {
    render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
        customerName="Maya"
        hasCustomer={false}
      />,
    );
    expect(screen.getByText("On the call:")).toBeInTheDocument();
    expect(screen.queryByText("Maya · Customer")).toBeNull();
  });

  it("shows just a name, or Someone, on a turn stored before roles and channels were kept", () => {
    render(
      <TranscriptView
        transcript={[
          ...plainCall,
          {
            id: "3",
            speaker_role: "actor",
            speaker_name: "Rowan",
            content: "Two",
            duration: 1,
          },
          {
            id: "4",
            speaker_role: "actor",
            content: "Hello?",
            duration: 1,
          },
        ]}
      />,
    );
    expect(screen.getAllByText("Rowan")).toHaveLength(1);
    expect(screen.getAllByText("Someone")).toHaveLength(1);
    expect(screen.queryByText("On the call:")).toBeNull();
    expect(screen.queryByText("Heard nearby")).toBeNull();
    expect(screen.queryByText(/undefined| ·$/)).toBeNull();
  });

  it("filters to the others on the call", async () => {
    render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
      />,
    );
    expect(chipLabels()).toEqual(["All", "Assistant", "Customer", "Others"]);
    await userEvent.click(screen.getByRole("button", { name: "Others" }));
    expect(screen.getByText("Make it two")).toBeInTheDocument();
    expect(screen.getByText("Hi, this is Sam")).toBeInTheDocument();
    expect(screen.queryByText("One ride please")).toBeNull();
    expect(screen.queryByText("Booked")).toBeNull();
  });

  it("shows every turn when Others was picked and the next call has none", async () => {
    const { rerender } = render(
      <TranscriptView
        transcript={withCallActors}
        participants={PARTICIPANTS}
      />,
    );
    await userEvent.click(screen.getByRole("button", { name: "Others" }));
    rerender(<TranscriptView transcript={plainCall} />);
    expect(screen.queryByText("No matching turns")).toBeNull();
    expect(screen.getByText("One ride please")).toBeInTheDocument();
    expect(screen.getByText("Booked")).toBeInTheDocument();
  });

  it("renders a call with only the customer and the agent as before", () => {
    render(<TranscriptView transcript={plainCall} customerName="Maya" />);
    expect(chipLabels()).toEqual(["All", "Assistant", "Customer"]);
    expect(screen.queryByText("On the call:")).toBeNull();
    expect(screen.queryByText(/^Others/)).toBeNull();
    expect(screen.getByText(/^Customer \d+%$/)).toBeInTheDocument();
    expect(screen.getByText(/^Assistant \d+%$/)).toBeInTheDocument();
  });
});

const customer = {
  id: "1",
  speaker_role: "user",
  content: "Can I get a discount?",
  start_time_ms: 1000,
};

const showActions = (actions) =>
  render(
    <TranscriptView
      customerName="Maya"
      participants={[
        {
          id: "manager",
          name: "Arjun Mehta",
          role: "store manager",
          channel: null,
        },
      ]}
      transcript={[customer, ...functionCallTranscriptRows(actions)]}
    />,
  );

describe("world actors in voice transcripts", () => {
  it("shows a world actor's action as an event, with its raw record folded behind Details", async () => {
    showActions([
      {
        id: "approve-1",
        name: "crm.approve_discount",
        arguments: { percent: 20 },
        result: { approved: false },
        actor_id: "manager",
        kind: "world_actor_action",
        actor_name: "Arjun Mehta",
        actor_role: "store manager",
        outcome: "refused",
        start_time_ms: 2000,
      },
    ]);

    expect(screen.getByText("Arjun Mehta · store manager")).toBeInTheDocument();
    expect(
      screen.getByText("Refused · crm.approve_discount"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/Function call · crm.approve_discount/),
    ).toBeNull();
    expect(screen.queryByText(/args:/)).toBeNull();

    await userEvent.click(screen.getByRole("button", { name: /^Details/ }));
    expect(screen.getByText(/→ args: .*"percent":20/)).toBeInTheDocument();
    expect(
      screen.getByText(/← result: .*"approved":false/),
    ).toBeInTheDocument();
  });

  it("names how each action went: committed, refused or failed", () => {
    showActions(
      [
        ["committed", "crm.note"],
        ["refused", "crm.refund"],
        ["faulted", "crm.cancel"],
      ].map(([outcome, name], i) => ({
        id: `a-${i}`,
        name,
        outcome,
        error: outcome === "faulted" ? "timeout" : undefined,
        actor_id: "manager",
        kind: "world_actor_action",
        actor_name: "Arjun Mehta",
        start_time_ms: 2000 + i,
      })),
    );
    expect(screen.getByText("Committed · crm.note")).toBeInTheDocument();
    expect(screen.getByText("Refused · crm.refund")).toBeInTheDocument();
    expect(screen.getByText("Failed · crm.cancel")).toBeInTheDocument();
  });

  it("shows the name and the action, and says the outcome was not recorded, for a row stored without a role or an outcome", () => {
    // A nameless actor reads by its id.
    showActions([
      {
        id: "a",
        name: "crm.lookup",
        actor_id: "manager",
        kind: "world_actor_action",
        actor_name: "Arjun Mehta",
        outcome: "not_recorded",
        start_time_ms: 2000,
      },
      {
        id: "b",
        name: "crm.hold",
        actor_id: "clerk",
        kind: "world_actor_action",
        actor_name: "clerk",
        outcome: "a_code_this_page_has_no_word_for",
        start_time_ms: 3000,
      },
    ]);
    expect(screen.getByText("Arjun Mehta")).toBeInTheDocument();
    expect(screen.getByText("clerk")).toBeInTheDocument();
    expect(
      screen.getByText("Outcome not recorded · crm.lookup"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Outcome not recorded · crm.hold"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/undefined|^Action| ·$/)).toBeNull();
    expect(screen.queryByRole("button", { name: /^Details/ })).toBeNull();
  });

  it("keeps world actors off the line of who was on the call, and findable under Others", async () => {
    showActions([
      {
        id: "a",
        name: "crm.lookup",
        actor_id: "manager",
        kind: "world_actor_action",
        actor_name: "Arjun Mehta",
        actor_role: "store manager",
        outcome: "committed",
        start_time_ms: 2000,
      },
    ]);
    expect(screen.queryByText("On the call:")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Others" }));
    expect(screen.getByText("Committed · crm.lookup")).toBeInTheDocument();
    expect(screen.queryByText("Can I get a discount?")).toBeNull();
  });

  it("opens the fold when a search matched inside it, so the row shows why it stayed", async () => {
    const user = userEvent.setup();
    showActions([
      {
        id: "a",
        name: "crm.approve",
        arguments: { percent: 20 },
        actor_id: "manager",
        kind: "world_actor_action",
        actor_name: "Arjun Mehta",
        start_time_ms: 2000,
      },
    ]);
    await user.type(
      screen.getByPlaceholderText("Search transcript"),
      "percent",
    );
    expect(screen.getByText("percent").tagName).toBe("MARK");
  });
});
