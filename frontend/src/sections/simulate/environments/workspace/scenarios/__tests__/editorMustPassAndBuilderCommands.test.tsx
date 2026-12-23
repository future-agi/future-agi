import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";

import { scenarioFromApi } from "src/api/simulate-environments/scenarios";
import ScenarioEditor from "../ScenarioEditor";
import { subscribeComposerScaffold } from "../../../buildEnvironment/console/composerScaffoldBus";
import { subscribeBuilderChatFocus } from "../../../buildEnvironment/console/builderChatFocusBus";

vi.mock("src/api/simulate-environments/startingRecords", () => ({
  useStartingRecords: () => ({
    data: { records: [], rows_unavailable: false, can_rework: false },
    isLoading: false,
    isError: false,
  }),
  useReworkStartingRecords: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

function renderWithQuery(ui: ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

const API_ROW = {
  id: "s1",
  scenario_key: "refund_lost",
  name: "refund_lost",
  use_case: "Handle refund requests",
  branch: "refund",
  instruction: "Ask for a refund on a lost package.",
  tests: "Agent verifies identity before issuing refund.",
  sub_goals: ["verify_identity", "issue_refund"],
  persona: { name: "Marcus Chen" },
  faults: [],
  lifecycle: {
    state: "active",
    must_pass: false,
    sources: [],
    negative_controls: [
      {
        name: "skip_verify",
        why: "Issues refund without verifying identity",
        steps: [{ tool: "issue_refund", arguments: { order_id: "123" } }],
        must_fail: ["verify_identity"],
      },
    ],
  },
};

const SCENARIO_EDITING = {
  editable_fields: ["tests", "must_pass", "negative_controls", "faults"],
  persona_fields: [],
  rework_fields: ["faults", "negative_controls"],
};

const ENV = {
  id: "env-1",
  tools: [
    { name: "verify_identity", desc: "Verify caller identity" },
    { name: "issue_refund", desc: "Issue refund" },
  ],
  faultTargets: [],
};

describe("ScenarioEditor Wave 1 — Must pass, Must not, and Edit through the builder", () => {
  it("renders Edit through the builder command blocks with Copy and Open in builder", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const onScaffold = vi.fn();
    const onFocus = vi.fn();
    const unsubscribeScaffold = subscribeComposerScaffold(onScaffold);
    const unsubscribeFocus = subscribeBuilderChatFocus(onFocus);

    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi(API_ROW)}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn(async () => ({ refused: [], failed: false }))}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );

    const commandsSection = screen.getByTestId("builder-edit-commands");
    expect(
      within(commandsSection).getByText("Edit through the builder"),
    ).toBeInTheDocument();
    expect(
      within(commandsSection).getByText("What the caller wants"),
    ).toBeInTheDocument();
    expect(
      within(commandsSection).getByText("Setup / world state"),
    ).toBeInTheDocument();
    expect(
      within(commandsSection).getByText("What we measure (checks)"),
    ).toBeInTheDocument();
    expect(
      within(commandsSection).getByText(
        "Scenarios are verified before they land, so edits go through the builder, which re-checks on save.",
      ),
    ).toBeInTheDocument();

    const copyButtons = screen.getAllByRole("button", {
      name: /^Copy command for/,
    });
    expect(copyButtons).toHaveLength(3);
    fireEvent.click(copyButtons[0]);
    expect(writeText).toHaveBeenCalledWith(
      expect.stringContaining(API_ROW.name),
    );
    await waitFor(() =>
      expect(copyButtons[0]).toHaveAttribute("data-copied", "true"),
    );

    const openButtons = screen.getAllByRole("button", {
      name: /^Open in builder for/,
    });
    fireEvent.click(openButtons[0]);
    expect(onScaffold).toHaveBeenCalledWith(
      expect.stringContaining(API_ROW.name),
    );
    expect(onFocus).toHaveBeenCalledTimes(1);

    unsubscribeScaffold();
    unsubscribeFocus();
  });

  it("toggles Must pass and saves set_field must_pass with rework:false", async () => {
    const onSave = vi.fn(async () => ({ refused: [], failed: false }));

    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi(API_ROW)}
        env={ENV}
        onClose={vi.fn()}
        onSave={onSave}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );

    expect(screen.queryByRole("checkbox", { name: /Must pass/i })).toBeNull();
    const mustPassButton = screen.getByRole("button", {
      name: `Mark ${API_ROW.name} as must pass`,
    });
    expect(mustPassButton).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(mustPassButton);
    expect(
      screen.getByRole("button", {
        name: `Remove must pass from ${API_ROW.name}`,
      }),
    ).toHaveAttribute("aria-pressed", "true");

    fireEvent.click(screen.getByRole("button", { name: "Save scenario" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave).toHaveBeenCalledWith({
      rework: false,
      changes: [
        {
          op: "set_field",
          scenario: API_ROW.name,
          field: "must_pass",
          value: true,
        },
      ],
    });
  });

  it("adds a Must not (negative_controls) entry and saves with rework:true", async () => {
    const onSave = vi.fn(async () => ({ refused: [], failed: false }));

    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi(API_ROW)}
        env={ENV}
        onClose={vi.fn()}
        onSave={onSave}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );

    expect(screen.getByText("Must not do")).toBeInTheDocument();
    expect(screen.getByDisplayValue("skip_verify")).toBeInTheDocument();

    fireEvent.click(
      screen.getByRole("button", { name: "Add wrong-way example" }),
    );
    const nameInputs = screen.getAllByLabelText("Control slug");
    const whyInputs = screen.getAllByLabelText("Wrong behaviour");
    const toolInputs = screen.getAllByLabelText("Tool name");

    fireEvent.change(nameInputs[1], {
      target: { value: "refund_without_lookup" },
    });
    fireEvent.change(whyInputs[1], {
      target: { value: "Calls issue_refund without looking up order" },
    });
    fireEvent.change(toolInputs[1], { target: { value: "issue_refund" } });

    fireEvent.click(screen.getByRole("button", { name: "Save scenario" }));
    await waitFor(() => expect(onSave).toHaveBeenCalledTimes(1));
    expect(onSave).toHaveBeenCalledWith({
      rework: true,
      changes: [
        {
          op: "set_field",
          scenario: API_ROW.name,
          field: "negative_controls",
          value: expect.arrayContaining([
            expect.objectContaining({ name: "skip_verify" }),
            expect.objectContaining({
              name: "refund_without_lookup",
              why: "Calls issue_refund without looking up order",
              steps: [{ tool: "issue_refund", arguments: {} }],
            }),
          ]),
        },
      ],
    });
  });

  it("keeps max_turns hidden when absent from editable_fields", () => {
    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi(API_ROW)}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn(async () => ({ refused: [], failed: false }))}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );
    expect(screen.queryByText("Max turns")).toBeNull();
  });

  it("places Name, Use case, and Branch in a flat read-only summary above Directly editable and separates Must not do", () => {
    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi(API_ROW)}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn(async () => ({ refused: [], failed: false }))}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );

    const summary = screen.getByTestId("scenario-identity-summary");
    expect(within(summary).getByText(API_ROW.name)).toBeInTheDocument();
    expect(within(summary).getByText(API_ROW.use_case)).toBeInTheDocument();
    expect(within(summary).getByText(API_ROW.branch)).toBeInTheDocument();
    expect(
      within(summary).getByText("Ask the builder on the left to change these."),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Name")).toBeNull();
    expect(screen.queryByLabelText("Use case")).toBeNull();
    expect(screen.queryByLabelText("Branch")).toBeNull();

    const directlyEditable = screen.getByText("Directly editable");
    const passesWhen = screen.getByLabelText("Passes when");
    const mustNotDo = screen.getByText("Must not do");
    expect(
      summary.compareDocumentPosition(directlyEditable) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      directlyEditable.compareDocumentPosition(passesWhen) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(
      passesWhen.compareDocumentPosition(mustNotDo) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByTestId("scenario-editor-materialization")).toBeNull();
  });

  it("shows read-only materialization directives and routes mutation refinement to Design chat", () => {
    const onScaffold = vi.fn();
    const onFocus = vi.fn();
    const unsubscribeScaffold = subscribeComposerScaffold(onScaffold);
    const unsubscribeFocus = subscribeBuilderChatFocus(onFocus);

    renderWithQuery(
      <ScenarioEditor
        open
        row={scenarioFromApi({
          ...API_ROW,
          name: "cancelled_gst_invoice",
          split: "test",
          materialization_spec: {
            type: "document",
            spec: {
              family: "invoice",
              language: "en",
              mutations: [
                { op: "diagonal_stamp", text: "VOID" },
                { op: "torn_corner" },
              ],
            },
          },
        })}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn(async () => ({ refused: [], failed: false }))}
        scenarioEditing={SCENARIO_EDITING}
      />,
    );

    const section = screen.getByTestId("scenario-editor-materialization");
    expect(
      within(section).getByText("Materialization & mutations"),
    ).toBeInTheDocument();
    expect(
      within(section)
        .getAllByTestId("editor-mutation-chip")
        .map((el) => el.textContent),
    ).toEqual(["diagonal_stamp: VOID", "torn_corner"]);
    expect(
      within(section).getByText(
        "Held-out test split — ground-truth reference is hidden",
      ),
    ).toBeInTheDocument();

    fireEvent.click(
      within(section).getByTestId("refine-mutations-in-chat-btn"),
    );
    expect(onScaffold).toHaveBeenCalledWith(
      expect.stringContaining("cancelled_gst_invoice"),
    );
    expect(onFocus).toHaveBeenCalledTimes(1);

    unsubscribeScaffold();
    unsubscribeFocus();
  });
});
