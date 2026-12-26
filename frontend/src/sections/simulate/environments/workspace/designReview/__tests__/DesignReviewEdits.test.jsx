import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import DesignReviewStage from "../DesignReviewStage";
import RemoveImpactDialog from "../RemoveImpactDialog";
import {
  MAX_RULE_LENGTH,
  REVIEW_COPY,
  REVIEW_STATUS,
  RULE_COUNTER_FROM,
} from "../designReview.constants";

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() },
  };
});

vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

const axios = (await import("src/utils/axios")).default;
const { enqueueSnackbar } = await import("notistack");

const base = {
  status: REVIEW_STATUS.AWAITING,
  created_at: new Date().toISOString(),
  tables: [],
  tools: [{ id: "t1", name: "lookup_order", source: "agent_prompt" }],
  rules: [{ id: "r1", text: "Greet the caller." }],
  use_cases: [{ id: "u1", text: "Check an order.", planned_scenarios: 1 }],
  actors: [],
  unsupported: [],
  brief: {},
  edits: [],
};

let review;

function renderStage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return render(<DesignReviewStage envId="e1" />, { wrapper: Wrapper });
}

const approveButton = () =>
  screen.getByRole("button", { name: REVIEW_COPY.approve });

beforeEach(() => {
  vi.clearAllMocks();
  review = base;
  axios.get.mockImplementation(async (url) =>
    String(url).includes("impact")
      ? { data: { tools: [], rules: [] } }
      : { data: review },
  );
  axios.post.mockImplementation(async (url, edit) => {
    if (edit.op === "remove") {
      const key = { tool: "tools", use_case: "use_cases" }[edit.kind];
      review = {
        ...review,
        [key]: review[key].map((item) =>
          item.id === edit.id ? { ...item, removed: true } : item,
        ),
        edits: [
          ...review.edits,
          { edit_id: `e${review.edits.length}`, ...edit },
        ],
      };
    } else if (edit.op === "add") {
      const addedId = edit.id || `rule-added-${review.rules.length + 1}`;
      review = {
        ...review,
        rules: [
          ...review.rules,
          {
            id: addedId,
            text: edit.text,
            source: "your_change",
            edited: true,
            removed: false,
          },
        ],
        edits: [
          ...review.edits,
          { edit_id: `e${review.edits.length}`, ...edit, id: addedId },
        ],
      };
    } else {
      review = {
        ...review,
        rules: review.rules.map((rule) =>
          rule.id === edit.id
            ? { ...rule, text: edit.text, edited: true }
            : rule,
        ),
        edits: [
          ...review.edits.filter((one) => one.id !== edit.id),
          { edit_id: `e${review.edits.length}`, ...edit },
        ],
      };
    }
    return { data: review };
  });
});

const EDIT_RULE = REVIEW_COPY.editNamed(REVIEW_COPY.ruleN(1));

describe("DesignReviewStage edits", () => {
  it("keeps a removed tool in its table's row, marked Removed, with its own Undo", async () => {
    review = {
      ...base,
      tables: [{ id: "tb1", name: "orders", columns: ["order_id"] }],
      tools: [
        {
          id: "t1",
          name: "lookup_order",
          source: "agent_prompt",
          tables_read: ["orders"],
        },
      ],
    };
    const user = userEvent.setup();
    renderStage();
    await user.click(
      await screen.findByRole("button", {
        name: REVIEW_COPY.removeNamed("lookup_order"),
      }),
    );

    const undo = await screen.findByRole("button", {
      name: REVIEW_COPY.undoNamed("lookup_order"),
    });
    const row = screen.getByText("orders").closest("tr");
    expect(row).toContainElement(undo);
    expect(within(row).getByText(REVIEW_COPY.removed)).toBeInTheDocument();
  });

  it("undoes by the change's id and explains a change another tab already took back", async () => {
    const gone = "This change was already undone or replaced";
    axios.delete.mockRejectedValue({
      statusCode: 409,
      error: "design_edit_gone",
      message: gone,
    });
    const reviewReads = () =>
      axios.get.mock.calls.filter(([url]) => !String(url).includes("impact"))
        .length;
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(
      screen.getByRole("button", {
        name: REVIEW_COPY.removeNamed("lookup_order"),
      }),
    );
    const editId = review.edits[review.edits.length - 1].edit_id;
    const readsBefore = reviewReads();
    await user.click(
      await screen.findByRole("button", {
        name: REVIEW_COPY.undoNamed("lookup_order"),
      }),
    );

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(gone, { variant: "error" }),
    );
    expect(axios.delete).toHaveBeenCalledTimes(1);
    expect(String(axios.delete.mock.calls[0][0])).toContain(
      `/design-review/edits/${editId}/`,
    );
    await waitFor(() => expect(reviewReads()).toBeGreaterThan(readsBefore));
  });

  it("disables the last use case's Remove and says why", async () => {
    const user = userEvent.setup();
    renderStage();
    const row = (await screen.findByText("Check an order.")).closest(
      ".MuiStack-root",
    );
    const removeUseCase = within(row).getByRole("button", {
      name: REVIEW_COPY.remove,
    });

    expect(removeUseCase).toBeDisabled();
    await user.hover(removeUseCase.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      REVIEW_COPY.keepOneUseCase,
    );
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("holds Approve while a rule is being changed", async () => {
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");
    expect(approveButton()).toBeEnabled();

    await user.click(screen.getByRole("button", { name: EDIT_RULE }));
    expect(approveButton()).toBeDisabled();

    await user.click(screen.getByText(REVIEW_COPY.cancel));
    expect(approveButton()).toBeEnabled();
  });

  it("saves a rule once when Enter is pressed again while the save is in flight", async () => {
    let finish;
    axios.post.mockImplementationOnce(
      (url, edit) =>
        new Promise((resolve) => {
          finish = () => {
            review = {
              ...review,
              rules: [{ id: "r1", text: edit.text, edited: true }],
            };
            resolve({ data: review });
          };
        }),
    );
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(screen.getByRole("button", { name: EDIT_RULE }));
    const field = screen.getByRole("textbox", { name: REVIEW_COPY.ruleLabel });
    await user.type(field, " Always.{enter}");
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    await user.type(field, "{enter}");
    expect(axios.post).toHaveBeenCalledTimes(1);

    finish();
    await screen.findByText("Greet the caller. Always.");
  });

  it("keeps a long rule whole, counts near the limit and refuses one over it", async () => {
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");
    await user.click(screen.getByRole("button", { name: EDIT_RULE }));
    const field = screen.getByRole("textbox", { name: REVIEW_COPY.ruleLabel });
    const saveButton = screen.getByRole("button", { name: REVIEW_COPY.save });

    await user.clear(field);
    await user.paste("x".repeat(RULE_COUNTER_FROM));
    expect(
      screen.getByText(REVIEW_COPY.ruleLength(RULE_COUNTER_FROM)),
    ).toBeInTheDocument();
    expect(saveButton).toBeEnabled();

    await user.paste("x".repeat(MAX_RULE_LENGTH - RULE_COUNTER_FROM + 1));
    expect(field).toHaveValue("x".repeat(MAX_RULE_LENGTH + 1));
    expect(screen.getByText(REVIEW_COPY.ruleTooLong)).toBeInTheDocument();
    expect(saveButton).toBeDisabled();
    await user.type(field, "{enter}");
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("says the rule needs text when it is cleared", async () => {
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");
    await user.click(screen.getByRole("button", { name: EDIT_RULE }));
    await user.clear(
      screen.getByRole("textbox", { name: REVIEW_COPY.ruleLabel }),
    );
    expect(screen.getByText(REVIEW_COPY.ruleEmpty)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: REVIEW_COPY.save }),
    ).toBeDisabled();
  });
});

const isApprove = (url) => String(url).includes("/design-review/approve/");

describe("DesignReviewStage approve", () => {
  it("sends one approve when Approve and build is clicked twice", async () => {
    axios.post.mockImplementation(() => new Promise(() => {}));
    renderStage();
    await screen.findByText("Greet the caller.");

    fireEvent.click(approveButton());
    fireEvent.click(approveButton());

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(isApprove(axios.post.mock.calls[0][0])).toBe(true);
  });

  it("shows the approved design, not an error, when the server says it is already approved", async () => {
    axios.post.mockImplementation(async (url) => {
      if (!isApprove(url)) return { data: review };
      review = { ...review, status: "approved" };
      throw {
        statusCode: 409,
        error: "design_review_closed",
        message: "This design was already approved",
      };
    });
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(approveButton());

    expect(await screen.findByText(REVIEW_COPY.approved)).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("says the design was discarded, never approved, when another tab discarded it", async () => {
    const closed = "This design was already discarded";
    axios.post.mockImplementation(async () => {
      review = { ...review, status: REVIEW_STATUS.DISCARDED };
      throw { statusCode: 409, error: "design_review_closed", message: closed };
    });
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(approveButton());

    expect(await screen.findByText(REVIEW_COPY.discarded)).toBeInTheDocument();
    expect(screen.queryByText(REVIEW_COPY.approved)).toBeNull();
    expect(enqueueSnackbar).toHaveBeenCalledWith(closed, { variant: "error" });
  });
});

describe("DesignReviewStage in a stale tab", () => {
  it("closes the editor and the edit controls when an edit finds the design already approved", async () => {
    const closed = "This design was already approved";
    axios.post.mockImplementation(async () => {
      review = { ...review, status: REVIEW_STATUS.APPROVED };
      throw { statusCode: 409, error: "design_review_closed", message: closed };
    });
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(screen.getByRole("button", { name: EDIT_RULE }));
    const field = screen.getByRole("textbox", { name: REVIEW_COPY.ruleLabel });
    await user.type(field, " Always.{enter}");

    expect(await screen.findByText(REVIEW_COPY.approved)).toBeInTheDocument();
    expect(
      screen.queryByRole("textbox", { name: REVIEW_COPY.ruleLabel }),
    ).toBeNull();
    expect(screen.queryByRole("button", { name: EDIT_RULE })).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: REVIEW_COPY.removeNamed("lookup_order"),
      }),
    ).toBeNull();
    expect(enqueueSnackbar).toHaveBeenCalledWith(closed, { variant: "error" });
  });
});

describe("DesignReviewStage removed items", () => {
  it("keeps every removed use case restorable, each by its own change", async () => {
    review = {
      ...base,
      use_cases: [
        { id: "u1", text: "Check an order.", planned_scenarios: 1 },
        { id: "u2", text: "Cancel an order.", planned_scenarios: 1 },
        { id: "u3", text: "Track a parcel.", planned_scenarios: 1 },
      ],
    };
    axios.delete.mockImplementation(async (url) => {
      const editId = String(url).split("/edits/")[1].replace("/", "");
      const undone = review.edits.find((edit) => edit.edit_id === editId);
      review = {
        ...review,
        use_cases: review.use_cases.map((one) =>
          one.id === undone.id ? { ...one, removed: false } : one,
        ),
        edits: review.edits.filter((edit) => edit.edit_id !== editId),
      };
      return { data: review };
    });
    const user = userEvent.setup();
    renderStage();
    const removeUseCase = async (text) => {
      const row = (await screen.findByText(text)).closest(".MuiStack-root");
      await user.click(
        within(row).getByRole("button", { name: REVIEW_COPY.remove }),
      );
    };

    await removeUseCase("Check an order.");
    await screen.findByRole("button", {
      name: REVIEW_COPY.undoNamed("Check an order."),
    });
    const firstEdit = review.edits[0].edit_id;
    await removeUseCase("Cancel an order.");

    expect(
      await screen.findByRole("button", {
        name: REVIEW_COPY.undoNamed("Cancel an order."),
      }),
    ).toBeEnabled();
    await user.click(
      screen.getByRole("button", {
        name: REVIEW_COPY.undoNamed("Check an order."),
      }),
    );

    await waitFor(() => expect(axios.delete).toHaveBeenCalledTimes(1));
    expect(String(axios.delete.mock.calls[0][0])).toContain(
      `/design-review/edits/${firstEdit}/`,
    );
    expect(
      await screen.findByRole("button", {
        name: REVIEW_COPY.undoNamed("Cancel an order."),
      }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: REVIEW_COPY.undoNamed("Check an order."),
      }),
    ).toBeNull();
  });
  it("adds a new rule from the Rules section and displays From your change", async () => {
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(screen.getByRole("button", { name: REVIEW_COPY.addRule }));
    expect(approveButton()).toBeDisabled();

    const input = screen.getByLabelText(REVIEW_COPY.addRuleLabel);
    await user.type(input, "Never issue refunds over $500 without manager approval.");
    await user.click(screen.getByRole("button", { name: REVIEW_COPY.addRuleSave }));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/design-review/edits/"),
        {
          op: "add",
          kind: "rule",
          text: "Never issue refunds over $500 without manager approval.",
        },
      ),
    );
    expect(
      await screen.findByText(
        "Never issue refunds over $500 without manager approval.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("From your change")).toBeInTheDocument();
  });

  it("enforces non-empty text and MAX_RULE_LENGTH when adding a rule", async () => {
    const user = userEvent.setup();
    renderStage();
    await screen.findByText("Greet the caller.");

    await user.click(screen.getByRole("button", { name: REVIEW_COPY.addRule }));
    const addBtn = screen.getByRole("button", { name: REVIEW_COPY.addRuleSave });
    expect(addBtn).toBeDisabled();

    const input = screen.getByLabelText(REVIEW_COPY.addRuleLabel);
    fireEvent.change(input, {
      target: { value: "a".repeat(MAX_RULE_LENGTH + 1) },
    });
    expect(screen.getByRole("alert")).toHaveTextContent(REVIEW_COPY.ruleTooLong);
    expect(addBtn).toBeDisabled();

    await user.click(screen.getByRole("button", { name: REVIEW_COPY.cancel }));
    expect(screen.queryByLabelText(REVIEW_COPY.addRuleLabel)).not.toBeInTheDocument();
  });

  it("shows Add rule even when the proposal starts with no rules", async () => {
    review = { ...base, rules: [] };
    renderStage();
    expect(
      await screen.findByRole("button", { name: REVIEW_COPY.addRule }),
    ).toBeInTheDocument();
  });

});

describe("DesignReviewStage remove impact warnings", () => {
  it("always warns before removing a tool called by agent code even when impact is empty", async () => {
    review = {
      ...base,
      tools: [{ id: "t1", name: "lookup_order", source: "agent_code" }],
      use_cases: [{ id: "u1", text: "Greet the caller.", planned_scenarios: 1 }],
    };
    const user = userEvent.setup();
    renderStage();

    await user.click(
      await screen.findByRole("button", {
        name: REVIEW_COPY.removeNamed("lookup_order"),
      }),
    );

    expect(
      await screen.findByText(REVIEW_COPY.removeTitle("lookup_order")),
    ).toBeInTheDocument();
    expect(screen.getByText(REVIEW_COPY.agentStillCalls)).toBeInTheDocument();
    expect(axios.post).not.toHaveBeenCalled();

    await user.click(
      screen.getByRole("button", { name: REVIEW_COPY.removeAnyway }),
    );
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/edits/"),
        expect.objectContaining({ op: "remove", kind: "tool", id: "t1" }),
      ),
    );
  });

  it("lists affected rules and matching use cases in the remove impact dialog", async () => {
    review = {
      ...base,
      tools: [{ id: "t1", name: "cancel_booking", source: "agent_prompt" }],
      rules: [
        { id: "r1", text: "Verify identity before calling cancel_booking." },
      ],
      use_cases: [
        {
          id: "u1",
          text: "Customer asks to cancel booking after checkout.",
          planned_scenarios: 1,
        },
        {
          id: "u2",
          text: "Customer checks store hours.",
          planned_scenarios: 1,
        },
      ],
    };
    axios.get.mockImplementation(async (url) =>
      String(url).includes("impact")
        ? {
            data: {
              tools: [],
              rules: [
                {
                  id: "r1",
                  text: "Verify identity before calling cancel_booking.",
                },
              ],
            },
          }
        : { data: review },
    );
    const user = userEvent.setup();
    renderStage();

    await user.click(
      await screen.findByRole("button", {
        name: REVIEW_COPY.removeNamed("cancel_booking"),
      }),
    );

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(REVIEW_COPY.removeTitle("cancel_booking")),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(REVIEW_COPY.removeAffectedRules(1)),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(REVIEW_COPY.removeAffectedUseCases(1)),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Verify identity before calling cancel_booking.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Customer asks to cancel booking after checkout.",
      ),
    ).toBeInTheDocument();
  });

  it("opens the remove impact dialog when only a matching use case is affected", async () => {
    review = {
      ...base,
      tools: [{ id: "t1", name: "cancel_booking", source: "agent_prompt" }],
      rules: [],
      use_cases: [
        {
          id: "u1",
          text: "Customer asks to cancel booking after checkout.",
          planned_scenarios: 1,
        },
        {
          id: "u2",
          text: "Customer checks store hours.",
          planned_scenarios: 1,
        },
      ],
    };
    const user = userEvent.setup();
    renderStage();

    await user.click(
      await screen.findByRole("button", {
        name: REVIEW_COPY.removeNamed("cancel_booking"),
      }),
    );

    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText(REVIEW_COPY.removeTitle("cancel_booking")),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByText(REVIEW_COPY.agentStillCalls),
    ).toBeNull();
    expect(
      within(dialog).getByText(REVIEW_COPY.removeAffectedUseCases(1)),
    ).toBeInTheDocument();
    expect(
      within(dialog).getByText(
        "Customer asks to cancel booking after checkout.",
      ),
    ).toBeInTheDocument();
    expect(
      within(dialog).queryByText("Customer checks store hours."),
    ).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();

    await user.click(
      within(dialog).getByRole("button", { name: REVIEW_COPY.removeAnyway }),
    );
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/edits/"),
        expect.objectContaining({ op: "remove", kind: "tool", id: "t1" }),
      ),
    );
  });

  it("leaves out an unsupported agent-called tool without the contradictory agent warning when impact is empty", async () => {
    review = {
      ...base,
      tools: [{ id: "t1", name: "charge_card", source: "agent_code" }],
      unsupported: [{ tool: "charge_card", reaches: ["Stripe"] }],
      use_cases: [{ id: "u1", text: "Greet the caller.", planned_scenarios: 1 }],
    };
    const user = userEvent.setup();
    renderStage();

    await user.click(
      await screen.findByRole("button", { name: REVIEW_COPY.leaveOut }),
    );

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/edits/"),
        expect.objectContaining({ op: "remove", kind: "tool", id: "t1" }),
      ),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("renders RemoveImpactDialog without React key warnings when rules omit id", () => {
    const errorSpy = vi.spyOn(console, "error").mockImplementation(vi.fn());
    try {
      render(
        <RemoveImpactDialog
          pending={{
            name: "search_hotels",
            impact: {
              tools: [],
              rules: [
                { index: 0, text: "Only book listed hotels" },
                { text: "Verify guest identity before booking" },
              ],
            },
          }}
          busy={false}
          onClose={vi.fn()}
          onConfirm={vi.fn()}
        />,
      );

      const dialog = screen.getByRole("dialog");
      expect(
        within(dialog).getByText("Only book listed hotels"),
      ).toBeInTheDocument();
      expect(
        within(dialog).getByText("Verify guest identity before booking"),
      ).toBeInTheDocument();
      const keyWarnings = errorSpy.mock.calls.filter((call) =>
        call.some(
          (arg) =>
            String(arg).includes("unique") && String(arg).includes("key"),
        ),
      );
      expect(keyWarnings).toHaveLength(0);
    } finally {
      errorSpy.mockRestore();
    }
  });
});
