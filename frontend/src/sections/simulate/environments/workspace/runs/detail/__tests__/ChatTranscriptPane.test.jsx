import { describe, expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import PropTypes from "prop-types";
import ChatTranscriptPane from "../ChatTranscriptPane";

function Pane(props) {
  return <ChatTranscriptPane participants={[]} hasCustomer {...props} />;
}
Pane.propTypes = { participants: PropTypes.array, hasCustomer: PropTypes.bool };

const plainChat = [
  { role: "customer", text: "One ride please" },
  { role: "agent", text: "Booked" },
];

const tabLabels = () =>
  screen.getAllByRole("tab").map((tab) => tab.textContent);

describe("ChatTranscriptPane", () => {
  it("highlights and scrolls to the turn it is asked to show", () => {
    const scrolled = vi.fn();
    Element.prototype.scrollIntoView = scrolled;
    render(
      <Pane
        turns={[
          ...plainChat,
          { role: "customer", text: "Second ask" },
          { role: "agent", text: "Done" },
        ]}
        focusTurn={{ turn: 2 }}
      />,
    );
    const row = screen.getByText("Second ask").closest("[data-focused]");
    expect(row).toHaveAttribute("data-focused", "true");
    expect(
      screen.getByText("One ride please").closest("[data-focused]"),
    ).toHaveAttribute("data-focused", "false");
    expect(scrolled).toHaveBeenCalled();
  });

  it("takes a step from before the caller spoke to the top of the transcript", () => {
    Element.prototype.scrollIntoView = vi.fn();
    render(
      <Pane
        turns={[
          { role: "agent", text: "Hello, how can I help?" },
          { role: "customer", text: "One ride please" },
        ]}
        focusTurn={{ turn: 0 }}
      />,
    );
    expect(
      screen.getByText("Hello, how can I help?").closest("[data-focused]"),
    ).toHaveAttribute("data-focused", "true");
  });

  it("names an actor with their role and how they were heard, and filters to them", async () => {
    render(
      <Pane
        customerName="Maya"
        participants={[
          {
            id: "roommate",
            name: "Rowan",
            role: "roommate",
            channel: "audio_mix",
          },
        ]}
        turns={[
          ...plainChat,
          {
            role: "actor",
            speakerName: "Rowan",
            actorRole: "roommate",
            channel: "audio_mix",
            text: "Make it two",
          },
        ]}
      />,
    );
    expect(screen.getAllByText("Rowan · roommate")).toHaveLength(2);
    expect(screen.getAllByText("Heard nearby")).toHaveLength(2);
    expect(screen.getByText("Maya · Customer")).toBeInTheDocument();
    expect(screen.queryByText(/call_actor/)).toBeNull();
    expect(tabLabels()).toEqual(["All", "Assistant", "Customer", "Others"]);
    await userEvent.click(screen.getByRole("tab", { name: "Others" }));
    expect(screen.getByText("Make it two")).toBeInTheDocument();
    expect(screen.queryByText("Booked")).toBeNull();
  });

  it("lists no customer on a run started by an actor's message, where no customer spoke", () => {
    render(
      <Pane
        customerName="Oliver"
        hasCustomer={false}
        participants={[
          {
            id: "manager",
            name: "Alex Vance",
            role: "Sales Manager",
            channel: "chat_message",
          },
        ]}
        turns={[
          {
            role: "actor",
            speakerName: "Alex Vance",
            actorRole: "Sales Manager",
            channel: "chat_message",
            text: "Apply the agreed 20% to deal 8.",
          },
          { role: "agent", text: "Requested approval." },
        ]}
      />,
    );
    expect(screen.queryByText("Oliver · Customer")).toBeNull();
    expect(
      screen.getAllByText("Alex Vance · Sales Manager").length,
    ).toBeGreaterThan(0);
  });

  it("falls back to All when Others was picked and the next call has none", async () => {
    const { rerender } = render(
      <Pane
        participants={[{ id: "friend", channel: "chat_message" }]}
        turns={[...plainChat, { role: "actor", text: "Hello?" }]}
      />,
    );
    await userEvent.click(screen.getByRole("tab", { name: "Others" }));
    rerender(<Pane turns={plainChat} />);
    expect(screen.getByRole("tab", { selected: true })).toHaveTextContent(
      "All",
    );
    expect(screen.getByText("Booked")).toBeInTheDocument();
  });

  it("shows just Someone for an actor an older call kept no name for", () => {
    render(<Pane turns={[...plainChat, { role: "actor", text: "Hello?" }]} />);
    expect(screen.getAllByText("Someone")).toHaveLength(1);
    expect(screen.queryByText(/undefined/)).toBeNull();
  });

  it("renders a chat with only the customer and the agent as before", () => {
    render(<Pane customerName="Maya" turns={plainChat} />);
    expect(tabLabels()).toEqual(["All", "Assistant", "Customer"]);
    expect(screen.queryByText("On the call:")).toBeNull();
  });

  it("labels a scenario's own task as the task, with no customer", () => {
    render(
      <Pane
        customerName={null}
        hasCustomer={false}
        turns={[
          { role: "task", text: "Nightly reconciliation: post deal 9." },
          { role: "agent", text: "Posted." },
        ]}
      />,
    );
    expect(screen.getByText(/· Task$/)).toBeInTheDocument();
    expect(screen.queryByText(/Customer/)).toBeNull();
    expect(tabLabels()).toEqual(["All", "Assistant"]);
  });

  it("names a world actor with their role and shows their action as an event", async () => {
    render(
      <Pane
        turns={[
          { role: "customer", text: "Can I get a discount?" },
          {
            role: "world_actor",
            speakerName: "Pat Lee",
            actorRole: "store manager",
            text: 'Refused · crm.approve_discount\n→ args: {"percent":20}',
          },
          { role: "world_actor", text: "crm.reject_discount" },
        ]}
      />,
    );

    // On their own turns only: acting in the world doesn't put them on the call.
    expect(screen.getByText("Pat Lee · store manager")).toBeInTheDocument();
    expect(screen.getByText("Someone")).toBeInTheDocument();
    expect(screen.queryByText("On the call:")).toBeNull();
    expect(
      screen.getByText("Refused · crm.approve_discount"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/args:/)).toBeNull();
    expect(screen.queryByText(/world_actor|in the world/)).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: /^Details/ }));
    expect(screen.getByText(/args:/)).toBeInTheDocument();
  });

  it("opens a world action's fold when a search matched inside it", async () => {
    render(
      <Pane
        turns={[
          {
            role: "world_actor",
            speakerName: "Pat Lee",
            text: 'crm.approve_discount\n→ args: {"percent":20}',
          },
        ]}
      />,
    );
    await userEvent.type(
      screen.getByPlaceholderText("Search transcript"),
      "percent{Enter}",
    );
    expect(screen.getByText(/args:/)).toBeInTheDocument();
  });

  it("groups tool rows between messages, under the label the server gives each", async () => {
    render(
      <Pane
        turns={[
          { role: "customer", text: "Where is my order?" },
          {
            role: "tool",
            text: "get_order",
            toolCalls: [
              { name: "get_order", arguments: { id: "AB-1" }, result: [] },
            ],
          },
          {
            role: "tool",
            text: "Billing",
            toolCalls: [{ name: "Billing", delegated_to: "Billing" }],
            toolLabel: "Served label",
          },
          { role: "agent", text: "It ships today." },
        ]}
      />,
    );

    // The row's kind is the server's to say; the pane never reads it from the calls.
    expect(screen.getByRole("button", { name: /2 steps/ })).toBeInTheDocument();
    const rows = screen.getAllByTestId("tool-call-row");
    expect(rows[0]).toHaveTextContent('get_order"AB-1"No results');
    expect(rows[1]).toHaveTextContent("Served label · Billing");
    // The call is said once: no repeated code line under it.
    expect(screen.queryByText(/get_order\(/)).toBeNull();
    expect(screen.getByText("It ships today.")).toBeInTheDocument();
  });

  it("collapses a long run of calls and opens it when a search matches inside", async () => {
    const calls = Array.from({ length: 7 }, (_, i) => ({
      role: "tool",
      text: `find_similar_tickets ticket-${i}`,
      toolCalls: [
        {
          name: "find_similar_tickets",
          arguments: { text: `ticket-${i}` },
          result: [],
        },
      ],
    }));
    render(<Pane turns={[{ role: "customer", text: "File it" }, ...calls]} />);
    expect(
      screen.getByRole("button", { name: /7 tool calls/ }),
    ).toHaveTextContent("find_similar_tickets ×7");
    expect(screen.queryByTestId("tool-call-row")).toBeNull();
    await userEvent.type(
      screen.getByPlaceholderText("Search transcript"),
      "ticket-3{Enter}",
    );
    expect(screen.getByTestId("tool-call-row")).toHaveTextContent('"ticket-3"');
  });
  it("searches a tool row by the calls it shows, not its hidden text", async () => {
    render(
      <Pane
        turns={[
          { role: "customer", text: "File it" },
          {
            role: "tool",
            text: "raw row text",
            toolCalls: [
              { name: "create_ticket", arguments: { title: "kafka lag" } },
            ],
          },
        ]}
      />,
    );
    const search = screen.getByPlaceholderText("Search transcript");
    await userEvent.type(search, "kafka{Enter}");
    expect(screen.getByTestId("tool-call-row")).toHaveTextContent("kafka");
    await userEvent.clear(search);
    await userEvent.type(search, "raw row text{Enter}");
    expect(screen.queryByTestId("tool-call-group")).toBeNull();
    expect(screen.getByText("No turns match that filter.")).toBeInTheDocument();
  });

  it("formats relative timestamps from 0:00 and clamps negative offsets instead of negative clock text", () => {
    render(
      <Pane
        turns={[
          { role: "customer", text: "Check my order", at: 0 },
          {
            role: "tool",
            text: "lookup_order",
            at: -1.5,
            toolCalls: [{ name: "lookup_order", arguments: { id: "A100" } }],
          },
          { role: "agent", text: "Shipped today", at: 65 },
        ]}
      />,
    );

    expect(screen.getByText(/0:00 · Customer/)).toBeInTheDocument();
    expect(screen.getByText(/1:05 · Assistant/)).toBeInTheDocument();
    const toolRow = screen.getByTestId("tool-call-row");
    expect(toolRow).toHaveTextContent("0:00");
    expect(toolRow).not.toHaveTextContent(/-\d+:-?\d+/);
    expect(toolRow).not.toHaveTextContent("-1");
  });

  it("folds a reply's reasoning away and opens it on ask or on a search match", async () => {
    render(
      <Pane
        turns={[
          { role: "customer", text: "Can I get a refund?" },
          {
            role: "agent",
            text: "Yes, it qualifies.",
            thinking: "Check the 30-day window.",
          },
        ]}
      />,
    );
    expect(screen.queryByTestId("transcript-thinking")).not.toBeInTheDocument();
    await userEvent.click(
      screen.getByRole("button", { name: /show reasoning/i }),
    );
    expect(screen.getByTestId("transcript-thinking")).toHaveTextContent(
      "Check the 30-day window.",
    );
    await userEvent.click(
      screen.getByRole("button", { name: /hide reasoning/i }),
    );
    expect(screen.queryByTestId("transcript-thinking")).not.toBeInTheDocument();

    await userEvent.type(
      screen.getByPlaceholderText("Search transcript"),
      "30-day{Enter}",
    );
    expect(screen.queryByText("Can I get a refund?")).not.toBeInTheDocument();
    expect(screen.getByText("Yes, it qualifies.")).toBeInTheDocument();
    expect(screen.getByTestId("transcript-thinking")).toBeInTheDocument();
  });
});
