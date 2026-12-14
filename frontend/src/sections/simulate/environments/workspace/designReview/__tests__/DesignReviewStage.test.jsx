import { describe, it, expect, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import DesignReviewStage from "../DesignReviewStage";
import { REVIEW_STATUS } from "../designReview.constants";

const review = {
  status: REVIEW_STATUS.AWAITING,
  created_at: new Date().toISOString(),
  tables: [],
  tools: [],
  rules: [{ id: "r1", text: "Greet the caller." }],
  use_cases: [{ id: "u1", text: "Check an order.", planned_scenarios: 2 }],
  actors: [],
  unsupported: [],
  brief: {},
  revision: "a".repeat(64),
};

const mutation = { mutate: vi.fn(), isPending: false };
const discard = { mutate: vi.fn(), isPending: false };
let current = review;

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock(
  "src/api/simulate-environments/designReview",
  async (importOriginal) => ({
    isDesignClosed: (await importOriginal()).isDesignClosed,
    getDesignImpact: vi.fn(),
    useDesignReview: () => ({
      data: current,
      isLoading: false,
      isError: false,
      refetch: vi.fn(),
    }),
    useAddDesignEdit: () => mutation,
    useUndoDesignEdit: () => mutation,
    useApproveDesign: () => mutation,
    useDiscardDesign: () => discard,
  }),
);

vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: () => ({ data: undefined }),
}));

vi.mock("../../../hooks/useSimulationAccess", () => ({
  default: () => ({ canEdit: true, canRun: true }),
}));

describe("DesignReviewStage with no tools or records", () => {
  it("lets an agent with rules and use cases be approved", () => {
    current = review;
    render(<DesignReviewStage envId="e1" />);
    expect(screen.queryByText(/nothing to build yet/i)).toBeNull();
    expect(screen.getByText("Check an order.")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
  });

  it("approves the revision it shows", () => {
    current = review;
    mutation.mutate.mockClear();
    render(<DesignReviewStage envId="e1" />);
    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));
    expect(mutation.mutate).toHaveBeenCalledWith(
      review.revision,
      expect.any(Object),
    );
  });

  it("says so when someone approved a different design first", async () => {
    current = review;
    const changed =
      "Someone approved a different version of this design; that one is being built";
    mutation.mutate.mockImplementationOnce((revision, { onError }) =>
      onError({
        statusCode: 409,
        error: "design_review_changed",
        message: changed,
      }),
    );
    render(<DesignReviewStage envId="e1" />);
    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(changed, {
        variant: "error",
      }),
    );
  });

  it("blocks approval when the design has nothing in it", () => {
    current = { ...review, rules: [], use_cases: [] };
    render(<DesignReviewStage envId="e1" />);
    expect(screen.getByText(/nothing to build yet/i)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
  });
});

describe("DesignReviewStage with a design that cannot be approved", () => {
  it.each([
    ["an empty design", { rules: [], use_cases: [] }],
    ["a design whose agent changed", { agent_changed: true }],
  ])("offers to discard %s and start again", (_label, change) => {
    current = { ...review, ...change };
    discard.mutate.mockClear();
    render(<DesignReviewStage envId="e1" />);
    expect(
      screen.getByText(/create the environment again/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    fireEvent.click(screen.getByRole("button", { name: "Discard design" }));

    expect(discard.mutate).toHaveBeenCalledTimes(1);
  });

  it("offers no discard on a design that can be approved", () => {
    current = review;
    render(<DesignReviewStage envId="e1" />);
    expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();
  });
});

describe("DesignReviewStage while a rule is being edited", () => {
  it("keeps Approve usable when a refetch removes the edited rule", () => {
    current = {
      ...review,
      rules: [
        { id: "r1", text: "Greet the caller." },
        { id: "r2", text: "Confirm the order." },
      ],
    };
    const { rerender } = render(<DesignReviewStage envId="e1" />);
    fireEvent.click(screen.getAllByRole("button", { name: /^edit/i })[0]);
    current = {
      ...current,
      rules: [current.rules[1]],
      edits: [{ edit_id: "x", op: "remove", kind: "rule", id: "r1" }],
    };
    rerender(<DesignReviewStage envId="e1" />);
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
  });

  it("ends the edit when the Rules section is collapsed", async () => {
    current = review;
    render(<DesignReviewStage envId="e1" />);
    fireEvent.click(screen.getByRole("button", { name: /^Edit/ }));
    expect(screen.getByRole("textbox", { name: "Rule" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Rules/ }));
    await waitFor(() =>
      expect(screen.queryByRole("textbox", { name: "Rule" })).toBeNull(),
    );
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
  });
});

describe("DesignReviewStage untestable rules", () => {
  it("renders a warning listing untestable rules and their reasons", () => {
    current = {
      ...review,
      untestable_rules: [
        {
          id: "r1",
          text: "Greet the caller.",
          reason: "Voice greeting is handled outside the text harness",
          removed: false,
        },
        {
          id: "r2",
          text: "Removed rule.",
          reason: "Should stay hidden when removed",
          removed: true,
        },
      ],
    };
    render(<DesignReviewStage envId="e1" />);
    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("1 rule can't be tested automatically.");
    expect(alert).toHaveTextContent("Greet the caller.");
    expect(alert).toHaveTextContent(
      "Voice greeting is handled outside the text harness",
    );
    expect(alert).not.toHaveTextContent("Removed rule.");
  });

  it("renders no untestable-rules warning when all rules are testable", () => {
    current = { ...review, untestable_rules: [] };
    render(<DesignReviewStage envId="e1" />);
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
