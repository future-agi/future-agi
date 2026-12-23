import { describe, it, expect, vi } from "vitest";
import { screen, fireEvent, within } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { scenarioFromApi } from "src/api/simulate-environments/scenarios";
import ScenarioDrawer from "../ScenarioDrawer";

// A row exactly as the scenarios list API sends it.
const API_ROW = {
  id: "s1",
  scenario_key: "pricing_objection_handled",
  number: 3,
  name: "pricing_objection_handled",
  use_case: "Handle customer objections during sales inquiries.",
  instruction:
    "You run a small 5-person team.\nAsk why the plan costs more than a rival.",
  tests: "the agent explains the price and offers the cheaper plan",
  branch: "objection",
  persona: {
    name: "Marcus Chen",
    gender: "male",
    age_group: "40-50",
    occupation: "Founder",
    accent: "neutral",
    personality: "Cautious and skeptical",
  },
  sub_goals: ["acknowledges_concern", "offers_alternative"],
};

const UNAVAILABLE = {
  action: "refund",
  tool: "refund",
  mode: "unavailable",
  mode_label: "Unavailable",
  line: "refund: Unavailable on call 1",
  on_call: 1,
  delay_seconds: null,
  status: null,
  message: "",
};

const open = (apiRow = API_ROW, props = {}) =>
  render(
    <ScenarioDrawer
      row={scenarioFromApi(apiRow)}
      onClose={vi.fn()}
      onEdit={vi.fn()}
      {...props}
    />,
  );

describe("ScenarioDrawer", () => {
  it("places the source filename and its page or row beside the saved scenario", () => {
    open({
      ...API_ROW,
      source_citations: [
        { filename: "Returns.pdf", page: 2 },
        { filename: "Orders.csv", row: 7 },
      ],
    });
    expect(screen.getByText("Returns.pdf · Page 2")).toBeInTheDocument();
    expect(screen.getByText("Orders.csv · Row 7")).toBeInTheDocument();
    expect(screen.getByText(API_ROW.tests)).toBeInTheDocument();
  });

  it("shows grouped prototype sections inside scenario-sheet without the # row", () => {
    open();
    expect(screen.getByText("pricing_objection_handled")).toBeInTheDocument();
    const sheet = screen.getByTestId("scenario-sheet");
    expect(
      within(sheet).getByText("Hidden · the simulated customer's instruction"),
    ).toBeInTheDocument();
    expect(
      within(sheet).getByText("Hidden · how it's marked"),
    ).toBeInTheDocument();
    expect(within(sheet).queryByText("#")).toBeNull();
    const labels = [
      "Caller",
      "Brief",
      "Passes when",
      "Sub-goals",
    ].map((l) => within(sheet).getByText(l));
    labels
      .slice(1)
      .forEach((el, i) =>
        expect(
          labels[i].compareDocumentPosition(el) &
            Node.DOCUMENT_POSITION_FOLLOWING,
        ).toBeTruthy(),
      );
    // Ideal outcome = `tests`, word for word (no sentence rewriting).
    expect(
      screen.getByText(
        "the agent explains the price and offers the cheaper plan",
      ),
    ).toBeInTheDocument();
    // Caller = 20px initials circle + name · gender · age group.
    expect(screen.getByText("MC")).toBeInTheDocument();
    expect(screen.getByText("Marcus Chen")).toBeInTheDocument();
    expect(screen.getByText(/· Male · 40-50/)).toBeInTheDocument();
    // Same caller line as the table: no personality.
    expect(screen.queryByText(/Cautious/)).toBeNull();
    // Situation = `instruction`, unsplit.
    expect(
      screen.getByText(
        /You run a small 5-person team\.\s+Ask why the plan costs more than a rival\./,
      ),
    ).toBeInTheDocument();
    // Sub-goals, numbered, in the order sent.
    expect(screen.getByText("acknowledges_concern")).toBeInTheDocument();
    expect(screen.getByText("2.")).toBeInTheDocument();
  });

  it("leaves out what the table doesn't show", () => {
    open();
    expect(screen.queryByText("Scenario 3")).toBeNull();
    expect(screen.queryByText(API_ROW.use_case)).toBeNull();
    expect(screen.queryByText("Founder")).toBeNull();
    expect(screen.queryByText("Conversation flow")).toBeNull();
  });

  it("names a persona by role when it has no gender or age group, as the table does", () => {
    const row = scenarioFromApi({ ...API_ROW, persona: { name: "Dana Ops" } });
    row.persona.role = "IT admin";
    render(<ScenarioDrawer row={row} onClose={vi.fn()} />);
    expect(screen.getByText(/· IT admin/)).toBeInTheDocument();
  });

  it("drops a row the API left empty instead of filling it in", () => {
    open({ id: "s2", name: "bare", persona: {}, sub_goals: [] });
    expect(screen.queryByText("#")).toBeNull();
    expect(screen.queryByText("Passes when")).toBeNull();
    expect(screen.queryByText("Caller")).toBeNull();
    expect(screen.queryByText("Brief")).toBeNull();
    expect(screen.queryByText("Sub-goals")).toBeNull();
    // Without test conditions taken, a scenario that sets none shows no row for them.
    expect(screen.queryByText("Hidden · test conditions")).toBeNull();
  });

  it("reads the test conditions, even when the scenario sets none, while they are taken", () => {
    open(
      { id: "s2", name: "bare", persona: {}, sub_goals: [] },
      { testConditions: true },
    );
    expect(screen.getByText("Hidden · test conditions")).toBeInTheDocument();
    expect(screen.getByText("Tools behave normally")).toBeInTheDocument();
  });

  it("hands off to the editor from Edit, and hides Edit when locked", () => {
    const onEdit = vi.fn();
    const { unmount } = open(API_ROW, { onEdit });
    fireEvent.click(screen.getByRole("button", { name: "Edit scenario" }));
    expect(onEdit).toHaveBeenCalledWith(expect.objectContaining({ id: "s1" }));
    unmount();
    open(API_ROW, { locked: true });
    expect(screen.queryByRole("button", { name: "Edit scenario" })).toBeNull();
  });
});

describe("ScenarioDrawer actors", () => {
  it("says who else is in the scenario, when they enter and what they do, as the row resolves them", () => {
    open({
      ...API_ROW,
      actors: [
        {
          id: "friend",
          name: "Rowan",
          role: "a friend with the caller",
          channel: "audio_mix",
          side: "caller",
          effective_trigger: { kind: "mid_journey", turn: 2 },
          when_label: "After the agent's turn 2",
          timeout_label: null,
          instruction: "You want a second item.",
        },
      ],
    });
    expect(screen.getByText("Actors")).toBeInTheDocument();
    expect(screen.getByText("Rowan")).toBeInTheDocument();
    expect(
      screen.getByText(/a friend with the caller · After the agent's turn 2/),
    ).toBeInTheDocument();
    expect(screen.getByText("You want a second item.")).toBeInTheDocument();
  });

  it("names an actor who never speaks, with when it comes in and its wait in the server's words", () => {
    open({
      ...API_ROW,
      actors: [
        {
          id: "approver",
          name: "Avery Stone",
          role: "approves refunds",
          channel: null,
          side: "world",
          effective_trigger: { kind: "contacted" },
          when_label: "When the agent contacts them",
          timeout_label: "Waits 60 s, then it declines",
          instruction: "",
        },
      ],
    });
    expect(screen.getByText("Avery Stone")).toBeInTheDocument();
    expect(screen.queryByText("approver")).not.toBeInTheDocument();
    expect(
      screen.getByText(/approves refunds · When the agent contacts them/),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Waits 60 s, then it declines"),
    ).toBeInTheDocument();
  });

  it("has no actors row for a scenario that includes none", () => {
    open();
    expect(screen.queryByText("Actors")).not.toBeInTheDocument();
  });

  it("lists the actions an actor takes in the scenario, each with when the server says the world takes it", () => {
    open({
      ...API_ROW,
      actors: [
        {
          id: "approver",
          name: "Avery Stone",
          role: "",
          when_label: "From the start",
          timeout_label: null,
          actions: [
            { action: "approvals.put", when_label: "At the start" },
            {
              action: "tickets.change",
              trigger: { kind: "on_tool", tool: "refund" },
              when_label: "When the agent calls refund",
            },
          ],
        },
      ],
    });
    expect(
      screen.getByText("Takes approvals.put · At the start"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Takes tickets.change · When the agent calls refund"),
    ).toBeInTheDocument();
  });

  it("lists a scenario's test conditions under Hidden, each as the server resolved it", () => {
    open({
      ...API_ROW,
      faults: [
        {
          action: "orders.refund",
          tool: "orders.refund",
          mode: "timeout_after_commit",
          mode_label: "Runs, then the answer is lost",
          line: "orders.refund: Runs, then the answer is lost on call 1 after 5 s",
          on_call: 1,
          delay_seconds: 5,
          status: null,
          message: "",
        },
        {
          action: "inventory.reserve",
          tool: "inventory.reserve",
          mode: "unavailable",
          mode_label: "Unavailable",
          line: "inventory.reserve: Unavailable",
          on_call: null,
          delay_seconds: null,
          status: null,
          message: "",
        },
      ],
    });
    expect(screen.getByText("Hidden · test conditions")).toBeInTheDocument();
    expect(
      screen.getByText(
        "orders.refund: Runs, then the answer is lost on call 1 after 5 s",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("inventory.reserve: Unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByText("Tools behave normally")).toBeNull();
  });

  it("names a test condition by the tool the server resolved it to, with its route under it", () => {
    open({
      ...API_ROW,
      faults: [
        {
          action: "orders.update_status",
          tool: "update_order_status",
          mode: "error",
          mode_label: "Answers with an error",
          line: "update_order_status: Answers with an error on call 1 (503: The order status service is down)",
          on_call: 1,
          delay_seconds: null,
          status: 503,
          message: "The order status service is down",
        },
      ],
    });
    expect(
      screen.getByText(
        "update_order_status: Answers with an error on call 1 (503: The order status service is down)",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("orders.update_status")).toBeInTheDocument();
  });

  it.each([
    ["fault_unreachable", "Tool behaviour"],
    ["actor_no_door", "Actors"],
  ])(
    "says why the scenario cannot work as set, in the server's words, where its %s problem is",
    (code, rowLabel) => {
      const message = `The server says: ${code}`;
      open({
        ...API_ROW,
        actors: [
          {
            id: "approver",
            name: "Avery Stone",
            role: "",
            when_label: "When the agent contacts them",
            timeout_label: null,
          },
        ],
        faults: [UNAVAILABLE],
        door_problem: { code, message },
      });
      const line = screen.getByText(message);
      expect(line.closest(".sr")).toHaveTextContent(rowLabel);
    },
  );

  it("says nothing about a door when the server finds no problem", () => {
    open({
      ...API_ROW,
      faults: [UNAVAILABLE],
      door_problem: null,
    });
    expect(screen.queryByText(/cannot/)).toBeNull();
  });

  it("shows a test condition naming no tool by the server's line, never as null, with no route under it", () => {
    open({
      ...API_ROW,
      faults: [
        {
          action: "refunds.void",
          tool: null,
          mode: "unavailable",
          mode_label: "Unavailable",
          line: "refunds.void: Unavailable on call 1",
          on_call: 1,
          delay_seconds: null,
          status: null,
          message: "",
        },
      ],
    });
    expect(
      screen.getByText("refunds.void: Unavailable on call 1"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/null/)).toBeNull();
  });
});

describe("ScenarioDrawer status", () => {
  const withLifecycle = (lifecycle) => ({
    ...API_ROW,
    lifecycle: { must_pass: false, negative_controls: [], ...lifecycle },
  });

  it("lists each wrong-way example with whether the checks caught it", () => {
    open(
      withLifecycle({
        state: "active",
        proof: {
          proved: true,
          controls: [
            {
              name: "Refunds twice",
              why: "",
              ran: true,
              failed: true,
              assumed: [],
            },
            {
              name: "Skips the rule",
              why: "",
              ran: true,
              failed: false,
              assumed: [],
            },
          ],
        },
      }),
    );
    const rows = screen.getAllByTestId("wrong-way-row");
    expect(rows.map((one) => one.textContent)).toEqual([
      expect.stringContaining("Caught"),
      expect.stringContaining("Not caught"),
    ]);
  });

  it("says which check isn't measured, and why, without a hover", () => {
    const why =
      "refunded reads the tool calls, which this agent does not share with the test; it will read Not measured.";
    const row = (warning) =>
      withLifecycle({ state: "active", warning, warning_text: why });
    const { unmount } = open(row("evidence_not_captured"));
    expect(screen.getByText("Not measured")).toBeInTheDocument();
    expect(screen.getByText(why)).toBeInTheDocument();
    unmount();
    open(row("recorded_not_run"));
    expect(screen.queryByText("Not measured")).toBeNull();
  });

  it("doesn't call a scenario proved since then an older one", () => {
    open(
      withLifecycle({
        state: "kept_as_written",
        legacy: false,
        warning: "no_negative_control",
        warning_text:
          "Kept as written: no wrong-way example to prove the check can fail.",
        proof: { proved: false, controls: [] },
      }),
    );
    expect(screen.getByText("None yet.")).toBeInTheDocument();
    expect(screen.queryByText(/Saved before proofs existed/)).toBeNull();
  });

  it("says an older kept-as-written scenario has no wrong-way example yet", () => {
    open(
      withLifecycle({
        state: "kept_as_written",
        legacy: true,
        reason_text: null,
        warning_text: null,
        proof: null,
      }),
    );
    expect(
      screen.getByText("None yet. Saved before proofs existed."),
    ).toBeInTheDocument();
    expect(screen.getAllByText(/Kept as written/).length).toBeGreaterThan(0);
  });
});

describe("ScenarioDrawer sources", () => {
  it("shows where a scenario comes from, as the server words it", () => {
    open({
      ...API_ROW,
      lifecycle: {
        state: "active",
        must_pass: false,
        negative_controls: [],
        sources: [
          {
            kind: "evidence_case",
            ref: "E-12",
            label: "Based on evidence case E-12, not an exact replay",
            problem: "",
          },
        ],
      },
    });
    expect(
      screen.getByText("Based on evidence case E-12, not an exact replay"),
    ).toBeInTheDocument();
  });
});

describe("ScenarioDrawer media preview, mutations, and held-out split", () => {
  it("renders inline image preview with click-to-zoom modal, mutation chips, and held-out test banner", () => {
    const { container } = open({
      ...API_ROW,
      name: "[OCR] Cancelled GST invoice with diagonal VOID stamp",
      media_preview_url: "https://cdn.futureagi.com/scenarios/gst-void.png",
      media_kind: "image",
      split: "test",
      materialization_spec: {
        type: "document",
        spec: {
          family: "invoice",
          language: "en",
          field_overrides: {
            vendor_gstin: "SECRET_GSTIN_DO_NOT_LEAK",
          },
          mutations: [
            { op: "diagonal_stamp", text: "VOID", color: "#cc0000" },
            { op: "torn_corner" },
            {
              op: "handwritten_overwrite",
              value: "$999",
              corrected_text: "SECRET_CORRECTION",
            },
            { op: "office_scan" },
          ],
        },
      },
    });

    // Held-out test split banner (INV-2 UX) and zero leakage of field_overrides or mutation values
    expect(screen.getByTestId("scenario-heldout-banner")).toHaveTextContent(
      "Held-out test split — ground-truth reference is hidden",
    );
    expect(container.textContent).not.toContain("SECRET_GSTIN_DO_NOT_LEAK");
    expect(container.textContent).not.toContain("$999");
    expect(container.textContent).not.toContain("SECRET_CORRECTION");
    expect(container.textContent).not.toContain("diagonal_stamp: VOID");

    // Inline image preview + click-to-zoom modal
    const img = screen.getByTestId("scenario-drawer-image");
    expect(img).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/scenarios/gst-void.png",
    );
    expect(screen.queryByTestId("scenario-media-zoom-modal")).toBeNull();
    fireEvent.click(img);
    expect(
      screen.getByTestId("scenario-media-zoom-modal"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("scenario-drawer-image-zoomed")).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/scenarios/gst-void.png",
    );
    fireEvent.click(screen.getByRole("button", { name: "Close zoom preview" }));

    // Edge-case mutation chips on held-out test split show operator labels ONLY
    const chips = screen
      .getAllByTestId("scenario-mutation-chip")
      .map((el) => el.textContent);
    expect(chips).toEqual([
      "diagonal_stamp",
      "torn_corner",
      "handwritten_overwrite",
      "office_scan",
    ]);
  });

  it("renders inline audio player and acoustic mutation chips for ASR scenarios", () => {
    open({
      ...API_ROW,
      name: "[ASR] Street horn interruption during OTP readback",
      media_preview_url: "https://cdn.futureagi.com/scenarios/otp-horn.wav",
      media_kind: "audio",
      split: "train",
      materialization_spec: {
        type: "utterance",
        spec: {
          domain: "banking_ivr",
          acoustic_mutations: [
            { op: "street_horn_burst" },
            { op: "telephony_8k" },
          ],
        },
      },
    });

    const audio = screen.getByTestId("scenario-drawer-audio");
    expect(audio.tagName).toBe("AUDIO");
    expect(audio).toHaveAttribute("controls");
    expect(audio).toHaveAttribute("preload", "metadata");
    expect(audio).toHaveAttribute(
      "src",
      "https://cdn.futureagi.com/scenarios/otp-horn.wav",
    );
    expect(screen.queryByTestId("scenario-heldout-banner")).toBeNull();
    expect(
      screen.getAllByTestId("scenario-mutation-chip").map((el) => el.textContent),
    ).toEqual(["street_horn_burst", "telephony_8k"]);
  });

  it("renders neither media preview nor held-out banner for ordinary Chat/Voice/CUA rows", () => {
    open(API_ROW);
    expect(screen.queryByTestId("scenario-media-preview")).toBeNull();
    expect(screen.queryByTestId("scenario-materialization-section")).toBeNull();
    expect(screen.queryByTestId("scenario-heldout-banner")).toBeNull();
  });
});
