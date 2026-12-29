import { describe, it, expect, vi } from "vitest";
import {
  act,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { scenarioFromApi } from "src/api/simulate-environments/scenarios";
import ScenarioEditor from "../ScenarioEditor";
import {
  focusBuilderChat,
  subscribeBuilderChatFocus,
} from "../../../buildEnvironment/console/builderChatFocusBus";

const ROW_API = {
  id: "s1",
  scenario_key: "refund_lost",
  name: "refund_lost",
  instruction: "Ask for a refund.",
  tests: "refunds once",
  persona: { name: "Marcus Chen" },
  faults: [],
};
const ROW = scenarioFromApi(ROW_API);

// Each mode as the server lists it: the fields it takes and what it means for the agent.
const BEFORE = {
  mode: "timeout_before_commit",
  label: "Times out before it runs",
  fields: ["on_call", "delay_seconds"],
  hint: "The call waits, then times out.",
};
const AFTER = {
  mode: "timeout_after_commit",
  label: "Runs, then the answer is lost",
  fields: ["on_call", "delay_seconds"],
  hint: "The world makes the change, then the agent hears a timeout.",
};
const ERROR = {
  mode: "error",
  label: "Answers with an error",
  fields: ["on_call", "status", "message"],
  hint: "The service answers with the status and message you set.",
};
const DEFAULTS = { on_call: 1, delay_seconds: 30, status: 500 };
const BOUNDS = {
  on_call: { min: 1 },
  delay_seconds: { min: 0, max: 30 },
  status: { min: 400, max: 599 },
  message: { max_length: 500 },
};
const target = (tool, action, reachable, modes) => ({
  tool,
  action,
  reachable,
  writes: modes.includes(AFTER),
  modes,
  defaults: DEFAULTS,
  bounds: BOUNDS,
});

const ENV = {
  faultTargets: [
    target("apply_discount", "crm.apply_discount", true, [
      BEFORE,
      AFTER,
      ERROR,
    ]),
    target("lookup_order", "orders.lookup", true, [BEFORE, ERROR]),
    target("local_tool", "local_tool", false, []),
  ],
};

const EDITING = {
  editable_fields: ["tests", "faults"],
  persona_fields: [],
  rework_fields: ["faults"],
};

const openEditor = (
  onSave = vi.fn(async () => ({ refused: [], failed: false })),
  row = ROW,
  env = ENV,
) => {
  const onClose = vi.fn();
  render(
    <ScenarioEditor
      open
      row={row}
      env={env}
      onClose={onClose}
      onSave={onSave}
      scenarioEditing={EDITING}
    />,
  );
  return { onSave, onClose };
};

const pickTool = (name) => {
  fireEvent.mouseDown(
    within(screen.getByTestId("test-conditions")).getAllByRole("combobox")[0],
  );
  fireEvent.click(screen.getByRole("option", { name }));
};

describe("ScenarioEditor and the builder chat", () => {
  it("steps aside when the builder chat is asked to show a message, so the chat can be used", () => {
    const { onClose } = openEditor();

    focusBuilderChat("ask-1");

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("asks before dropping unsaved edits for the chat, and stays when the person keeps them", async () => {
    const { onClose } = openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );

    act(() => focusBuilderChat("ask-1"));

    expect(await screen.findByText("Discard changes?")).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByText("Discard changes?")).toBeNull(),
    );
    expect(onClose).not.toHaveBeenCalled();

    const shown = [];
    const stop = subscribeBuilderChatFocus((id) => shown.push(id));
    act(() => focusBuilderChat("ask-1"));
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    expect(onClose).toHaveBeenCalledTimes(1);
    // The chat is shown the question again once the editor is out of the way, as when nothing was unsaved.
    expect(shown).toEqual(["ask-1", "ask-1"]);
    stop();
  });
});

describe("ScenarioEditor test conditions", () => {
  it("adds a fault and saves it with the scenario", async () => {
    const { onSave, onClose } = openEditor();
    expect(screen.getByText("Hidden · test conditions")).toBeInTheDocument();
    expect(screen.getByText("Tools behave normally")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    const [{ changes, rework }] = onSave.mock.calls[0];
    expect(rework).toBe(true);
    expect(changes).toEqual([
      {
        op: "set_field",
        scenario: "refund_lost",
        field: "faults",
        value: [
          {
            action: "crm.apply_discount",
            mode: "timeout_before_commit",
            on_call: 1,
            delay_seconds: 30,
          },
        ],
      },
    ]);
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it("hides the test conditions where the server takes none and the scenario has none", () => {
    render(
      <ScenarioEditor
        open
        row={ROW}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn()}
        scenarioEditing={{
          ...EDITING,
          editable_fields: ["tests"],
          rework_fields: [],
        }}
      />,
    );
    expect(
      screen.queryByText("Hidden · test conditions"),
    ).not.toBeInTheDocument();
    expect(screen.queryByTestId("test-conditions")).not.toBeInTheDocument();
  });

  it("names an added fault by its tool, with the route under it", () => {
    openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    const list = within(screen.getByTestId("test-conditions"));
    expect(
      list.getByText("apply_discount: Times out before it runs"),
    ).toBeInTheDocument();
    expect(list.getByText("crm.apply_discount")).toBeInTheDocument();
  });

  it("offers each tool only the modes the server says the world can apply to it", async () => {
    openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    const whatHappens = () =>
      within(screen.getByTestId("test-conditions")).getAllByRole("combobox")[1];
    pickTool("apply_discount");
    fireEvent.mouseDown(whatHappens());
    fireEvent.click(
      screen.getByRole("option", { name: "Runs, then the answer is lost" }),
    );
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    // A tool that does not offer the picked mode takes the first one it does.
    pickTool("lookup_order");
    expect(whatHappens()).toHaveTextContent("Times out before it runs");
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    fireEvent.mouseDown(whatHappens());
    expect(
      screen.queryByRole("option", { name: "Runs, then the answer is lost" }),
    ).toBeNull();
    expect(
      screen.getByRole("option", { name: "Times out before it runs" }),
    ).toBeInTheDocument();
  });

  it("sends the numbers as typed, never clamped, so the server's refusal names them", async () => {
    const { onSave } = openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.change(screen.getByLabelText("Delay in seconds"), {
      target: { value: "90" },
    });
    fireEvent.change(screen.getByLabelText("On which call"), {
      target: { value: "0" },
    });
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0].changes[0].value).toEqual([
      {
        action: "crm.apply_discount",
        mode: "timeout_before_commit",
        on_call: 0,
        delay_seconds: 90,
      },
    ]);
  });

  it("keeps a stored condition's mode on its line even when its tool now only reads", () => {
    openEditor(
      undefined,
      scenarioFromApi({
        ...ROW_API,
        faults: [
          {
            action: "orders.lookup",
            tool: "lookup_order",
            mode: "timeout_after_commit",
            mode_label: "Runs, then the answer is lost",
            line: "lookup_order: Runs, then the answer is lost on call 1",
            on_call: 1,
            delay_seconds: null,
            status: null,
            message: "",
          },
        ],
      }),
    );
    expect(
      within(screen.getByTestId("test-conditions")).getByText(
        "lookup_order: Runs, then the answer is lost on call 1",
      ),
    ).toBeInTheDocument();
  });

  it("says a fixed field is changed via the builder, not that it was proved", () => {
    openEditor();
    expect(
      screen.getByText("Ask the builder on the left to change these."),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Proved/)).toBeNull();
    expect(screen.queryByText(/proved, not described/)).toBeNull();
  });

  it("disables tools that run inside the agent", () => {
    openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    fireEvent.mouseDown(
      within(screen.getByTestId("test-conditions")).getAllByRole("combobox")[0],
    );
    expect(screen.getByRole("option", { name: "local_tool" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      screen.getByRole("option", { name: "apply_discount" }),
    ).not.toHaveAttribute("aria-disabled", "true");
  });

  it("says on hover why a tool inside the agent cannot be picked, and a click on it picks nothing", async () => {
    openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    const list = within(screen.getByTestId("test-conditions")).getAllByRole(
      "combobox",
    )[0];
    fireEvent.mouseDown(list);
    const label = within(
      screen.getByRole("option", { name: "local_tool" }),
    ).getByText("local_tool");

    fireEvent.mouseOver(label);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "This tool runs inside the agent, so it cannot be held",
    );
    fireEvent.click(label);
    expect(list).not.toHaveTextContent("local_tool");
  });

  it("shows the server's reason when a fault is refused", async () => {
    const onSave = vi.fn(async () => ({
      refused: [
        {
          field: "faults",
          why: "the test world cannot apply this test condition: on_call must be a whole number from 1",
          problems: [],
        },
      ],
      failed: false,
    }));
    const { onClose } = openEditor(onSave);
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "on_call must be a whole number from 1",
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("stays open with its edits on any refused receipt, saying why, not only a refused fault", async () => {
    const why = "the scenario's instruction must name the caller";
    const onSave = vi.fn(async () => ({
      refused: [{ field: "instruction", why, problems: [] }],
      failed: false,
    }));
    const { onClose } = openEditor(onSave);
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(await screen.findByRole("alert")).toHaveTextContent(why);
    expect(onClose).not.toHaveBeenCalled();
    // The edit is still there to correct.
    expect(screen.getByRole("button", { name: /save/i })).toBeEnabled();
  });

  it("fills a picked tool's numbers from its own defaults and bounds the inputs by them", () => {
    openEditor();
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    const delay = screen.getByLabelText("Delay in seconds");
    expect(delay).toHaveValue(30);
    expect(delay).toHaveAttribute("max", "30");
    expect(screen.getByLabelText("On which call")).toHaveValue(1);
  });

  it("sends a stored condition back as the scenario file keeps it, unchanged when only another field changes", async () => {
    const { onSave } = openEditor(
      undefined,
      scenarioFromApi({
        ...ROW_API,
        faults: [
          {
            action: "crm.apply_discount",
            tool: "apply_discount",
            mode: "error",
            mode_label: "Answers with an error",
            line: "apply_discount: Answers with an error on call 2 (503)",
            on_call: 2,
            delay_seconds: null,
            status: 503,
            message: "",
          },
        ],
      }),
    );
    fireEvent.click(
      within(screen.getByTestId("test-conditions")).getByRole("button", {
        name: "Remove",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0].changes[0].value).toEqual([]);
  });

  it("keeps the editor open with the edits when the save fails, and sends one save per click while one is in flight", async () => {
    let answer;
    const onSave = vi.fn(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const { onClose } = openEditor(onSave);
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    const save = screen.getByRole("button", { name: /save/i });
    fireEvent.click(save);
    expect(save).toBeDisabled();
    fireEvent.click(save);
    expect(onSave).toHaveBeenCalledTimes(1);
    answer({ refused: [], failed: true });
    await waitFor(() => expect(save).toBeEnabled());
    expect(onClose).not.toHaveBeenCalled();
    expect(
      within(screen.getByTestId("test-conditions")).getByText(
        /apply_discount: Times out before it runs/,
      ),
    ).toBeInTheDocument();
  });

  it("shows only the fields the picked mode takes, with its hint and bounds, and sends each as typed", async () => {
    const SLOW = {
      mode: "slow",
      label: "Answers slowly",
      fields: ["on_call", "delay_seconds"],
      hint: "The answer comes late but comes.",
    };
    const { onSave } = openEditor(undefined, ROW, {
      faultTargets: [
        target("apply_discount", "crm.apply_discount", true, [ERROR, SLOW]),
      ],
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    // An error takes a status and a message, never a delay.
    expect(
      screen.getByText(
        "The service answers with the status and message you set.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Delay in seconds")).toBeNull();
    expect(screen.getByLabelText("Message")).toHaveAttribute(
      "maxlength",
      "500",
    );
    expect(screen.getByLabelText("On which call")).toHaveAttribute("min", "1");
    // A mode the FE has never heard of shows the fields the server lists for it.
    fireEvent.mouseDown(
      within(screen.getByTestId("test-conditions")).getAllByRole("combobox")[1],
    );
    fireEvent.click(screen.getByRole("option", { name: "Answers slowly" }));
    expect(
      screen.getByText("The answer comes late but comes."),
    ).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Delay in seconds"), {
      target: { value: "" },
    });
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0].changes[0].value).toEqual([
      {
        action: "crm.apply_discount",
        mode: "slow",
        on_call: 1,
        delay_seconds: null,
      },
    ]);
  });

  it("takes the approval a mode needs from the served choices and its conditions as JSON, and sends both", async () => {
    const APPROVAL = {
      mode: "approval_required",
      label: "Needs approval first",
      fields: ["approval", "approved_when"],
      hint: "The call is refused until the approval is recorded.",
      approval_options: [
        { value: "approvals.put", label: "A manager's approval" },
      ],
    };
    const { onSave } = openEditor(undefined, ROW, {
      faultTargets: [
        target("apply_discount", "crm.apply_discount", true, [APPROVAL]),
        target("lookup_order", "orders.lookup", true, [BEFORE]),
      ],
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.mouseDown(screen.getByLabelText("Approval it needs"));
    fireEvent.click(
      screen.getByRole("option", { name: "A manager's approval" }),
    );
    const conditions = screen.getByLabelText("Approved when (optional)");
    const add = () =>
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1);
    fireEvent.change(conditions, { target: { value: "status approved" } });
    expect(add()).toBeDisabled();
    fireEvent.change(conditions, {
      target: { value: '{"status": "approved"}' },
    });
    expect(add()).toBeEnabled();
    fireEvent.click(add());
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0].changes[0].value).toEqual([
      {
        action: "crm.apply_discount",
        mode: "approval_required",
        approval: "approvals.put",
        approved_when: { status: "approved" },
      },
    ]);
  });

  it("offers a mode only for the tools the server serves it on", () => {
    openEditor(undefined, ROW, {
      faultTargets: [target("lookup_order", "orders.lookup", true, [BEFORE])],
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("lookup_order");
    fireEvent.mouseDown(
      within(screen.getByTestId("test-conditions")).getAllByRole("combobox")[1],
    );
    expect(
      screen.queryByRole("option", { name: "Needs approval first" }),
    ).toBeNull();
  });

  it("places each fault problem under the fault and field it names, not in one alert above the list", async () => {
    const onSave = vi.fn(async () => ({
      refused: [
        {
          field: "faults",
          why: "Two test conditions cannot be applied",
          problems: [
            { index: 1, field: "delay_seconds", message: "At most 30" },
            { index: 0, field: null, message: "This tool cannot be held" },
          ],
        },
      ],
      failed: false,
    }));
    const stored = (line, action) => ({
      action,
      tool: action,
      mode: "timeout_before_commit",
      mode_label: "Times out before it runs",
      line,
      on_call: 1,
      delay_seconds: 10,
      status: null,
      message: "",
    });
    openEditor(
      onSave,
      scenarioFromApi({
        ...ROW_API,
        faults: [
          stored("first: Times out", "first"),
          stored("second: Times out", "second"),
        ],
      }),
    );
    // A third condition makes the edit; the refusal names the two stored ones by their place in the list.
    fireEvent.click(
      screen.getByRole("button", { name: "Add a test condition" }),
    );
    pickTool("apply_discount");
    fireEvent.click(
      screen.getAllByRole("button", { name: "Add a test condition" }).at(-1),
    );
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    const delay = await screen.findByText("Delay in seconds: At most 30");
    expect(delay.parentElement).toHaveTextContent("second: Times out");
    expect(delay.parentElement).not.toHaveTextContent("first: Times out");
    expect(
      screen.getByText("This tool cannot be held").parentElement,
    ).toHaveTextContent("first: Times out");
    expect(
      screen.queryByText("Two test conditions cannot be applied"),
    ).toBeNull();

    // Removing the first condition never moves the second's problem onto another condition.
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    expect(screen.queryByText("first: Times out")).toBeNull();
    const still = screen.getByText("Delay in seconds: At most 30");
    expect(still.parentElement).toHaveTextContent("second: Times out");
    expect(screen.queryByText("This tool cannot be held")).toBeNull();
  });
});

describe("ScenarioEditor left while a save is on its way", () => {
  const OTHER = scenarioFromApi({
    ...ROW_API,
    id: "s2",
    scenario_key: "late_order",
    name: "late_order",
    tests: "says when the order arrives",
  });
  const saveButton = () => screen.getByRole("button", { name: /save/i });
  const passesWhen = () => screen.getByLabelText("Passes when");

  // Saves ROW, closes it and opens `next` before the save is answered.
  const leaveWhileSaving = (next) => {
    let answer;
    const onSave = vi.fn(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const onClose = vi.fn();
    const editor = (row) => (
      <ScenarioEditor
        open={!!row}
        row={row}
        env={ENV}
        onClose={onClose}
        onSave={onSave}
        scenarioEditing={EDITING}
      />
    );
    const { rerender } = render(editor(ROW));
    fireEvent.change(passesWhen(), { target: { value: "refunds in full" } });
    fireEvent.click(saveButton());
    rerender(editor(null));
    rerender(editor(next));
    fireEvent.change(passesWhen(), { target: { value: "a second edit" } });
    return {
      onSave,
      onClose,
      answer: (value) => act(async () => answer(value)),
    };
  };

  it("can't save the same scenario from its old text, and closes once it is saved", async () => {
    const { onSave, onClose, answer } = leaveWhileSaving(ROW);
    expect(saveButton()).toBeDisabled();
    fireEvent.click(saveButton());
    expect(onSave).toHaveBeenCalledTimes(1);

    await answer({ refused: [], failed: false });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("says why the save was refused when the same scenario is open again", async () => {
    const { onClose, answer } = leaveWhileSaving(ROW);

    await answer({
      refused: [{ field: "tests", why: "name the order", problems: [] }],
      failed: false,
    });
    expect(screen.getByRole("alert")).toHaveTextContent("name the order");
    expect(saveButton()).toBeEnabled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each([
    ["saved", { refused: [], failed: false }],
    ["failed", { refused: [], failed: true, error: "Could not save" }],
  ])(
    "keeps another scenario open with its edits once the save has %s",
    async (_name, result) => {
      const { onClose, answer } = leaveWhileSaving(OTHER);

      await answer(result);
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(passesWhen()).toHaveValue("a second edit");
      expect(saveButton()).toBeEnabled();
    },
  );
});

describe("ScenarioEditor grading-only fields", () => {
  it("shows Grading only badge on Directly editable and omits duplicate read-only brief/sub-goals textareas", () => {
    render(
      <ScenarioEditor
        open
        row={ROW}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn()}
        scenarioEditing={EDITING}
        privateFields={["tests", "negative_controls"]}
      />,
    );
    expect(screen.getAllByText("Grading only")).toHaveLength(1);
    const directlyEditable = screen.getByText("Directly editable");
    expect(
      directlyEditable.compareDocumentPosition(
        screen.getByLabelText("Passes when"),
      ) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    expect(screen.queryByLabelText("Sub-goals")).toBeNull();
    expect(screen.queryByLabelText("What the caller wants")).toBeNull();
  });
});

describe("ScenarioEditor save refusal surfacing", () => {
  const TASK_SUBGOAL_REFUSAL =
    "This scenario only has worker sub-goals and no task sub-goal, so nothing about the task can be graded. Add at least one task sub-goal.";

  it("renders the backend refusal message even when test conditions are hidden", async () => {
    const onSave = vi.fn(async () => ({
      refused: [
        { field: "sub_tasks", why: TASK_SUBGOAL_REFUSAL, problems: [] },
      ],
      failed: false,
    }));
    const onClose = vi.fn();
    render(
      <ScenarioEditor
        open
        row={ROW}
        env={ENV}
        onClose={onClose}
        onSave={onSave}
        scenarioEditing={{
          ...EDITING,
          editable_fields: ["tests"],
          rework_fields: [],
        }}
      />,
    );
    expect(screen.queryByTestId("test-conditions")).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Passes when"), {
      target: { value: "refunds once with receipt" },
    });
    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      TASK_SUBGOAL_REFUSAL,
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("renders the backend 422 refusal message when save fails with an error", async () => {
    const onSave = vi.fn(async () => ({
      refused: [],
      failed: true,
      error: TASK_SUBGOAL_REFUSAL,
    }));
    const onClose = vi.fn();
    render(
      <ScenarioEditor
        open
        row={ROW}
        env={ENV}
        onClose={onClose}
        onSave={onSave}
        scenarioEditing={{
          ...EDITING,
          editable_fields: ["tests"],
          rework_fields: [],
        }}
      />,
    );

    fireEvent.change(screen.getByLabelText("Passes when"), {
      target: { value: "refunds once with receipt" },
    });
    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      TASK_SUBGOAL_REFUSAL,
    );
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("ScenarioEditor Passes when validation", () => {
  it("shows a validation error and disables Save scenario when Passes when is cleared or whitespace-only", () => {
    const onSave = vi.fn(async () => ({ refused: [], failed: false }));
    render(
      <ScenarioEditor
        open
        row={ROW}
        env={ENV}
        onClose={vi.fn()}
        onSave={onSave}
        scenarioEditing={{
          ...EDITING,
          editable_fields: ["tests", "must_pass"],
          rework_fields: [],
        }}
      />,
    );

    const passesWhen = screen.getByLabelText("Passes when");
    const saveButton = screen.getByRole("button", { name: "Save scenario" });

    expect(passesWhen).toBeRequired();
    expect(passesWhen).toHaveAttribute("aria-invalid", "false");
    expect(
      screen.getByText("What a pass looks like. Evals grade against this."),
    ).toBeInTheDocument();

    fireEvent.change(passesWhen, { target: { value: "" } });
    expect(passesWhen).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText("Required. Describe what a pass looks like."),
    ).toBeInTheDocument();
    expect(saveButton).toBeDisabled();

    fireEvent.click(
      screen.getByRole("button", { name: `Mark ${ROW.name} as must pass` }),
    );
    expect(saveButton).toBeDisabled();

    fireEvent.change(passesWhen, { target: { value: "   \n\t  " } });
    expect(passesWhen).toHaveAttribute("aria-invalid", "true");
    expect(
      screen.getByText("Required. Describe what a pass looks like."),
    ).toBeInTheDocument();
    expect(saveButton).toBeDisabled();

    fireEvent.click(saveButton);
    expect(onSave).not.toHaveBeenCalled();

    fireEvent.change(passesWhen, {
      target: { value: "Refunds once and confirms by email." },
    });
    expect(passesWhen).toHaveAttribute("aria-invalid", "false");
    expect(
      screen.getByText("What a pass looks like. Evals grade against this."),
    ).toBeInTheDocument();
    expect(saveButton).toBeEnabled();
  });

  it("blocks clearing Passes when on a row that also stores a hidden reviewed-source block", () => {
    const hidden =
      "\n\nReviewed source expectations: " +
      JSON.stringify({ citations: [], starting_facts: [] });
    const { onSave } = openEditor(
      undefined,
      scenarioFromApi({ ...ROW_API, tests: `refunds once${hidden}` }),
    );

    const passesWhen = screen.getByLabelText("Passes when");
    expect(passesWhen).toHaveValue("refunds once");

    fireEvent.change(passesWhen, { target: { value: "" } });
    expect(passesWhen).toHaveAttribute("aria-invalid", "true");
    const saveButton = screen.getByRole("button", { name: "Save scenario" });
    expect(saveButton).toBeDisabled();

    fireEvent.click(saveButton);
    expect(onSave).not.toHaveBeenCalled();
  });

  it("does not show a validation error when Passes when is read-only", () => {
    render(
      <ScenarioEditor
        open
        row={scenarioFromApi({ ...ROW_API, tests: "" })}
        env={ENV}
        onClose={vi.fn()}
        onSave={vi.fn()}
        scenarioEditing={{
          ...EDITING,
          editable_fields: ["faults"],
        }}
      />,
    );

    const passesWhen = screen.getByLabelText("Passes when");
    expect(passesWhen).not.toBeRequired();
    expect(passesWhen).toHaveAttribute("aria-invalid", "false");
    expect(
      screen.queryByText("Required. Describe what a pass looks like."),
    ).toBeNull();
  });
});
