import { describe, it, expect, vi, beforeAll, afterAll } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";

// Expose each icon's name so assertions can distinguish shield & status icons.
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));

const originalScroll = Object.getOwnPropertyDescriptor(
  Element.prototype,
  "scrollIntoView",
);
beforeAll(() =>
  Object.defineProperty(Element.prototype, "scrollIntoView", {
    configurable: true,
    value: vi.fn(),
  }),
);
afterAll(() => {
  if (originalScroll) {
    Object.defineProperty(Element.prototype, "scrollIntoView", originalScroll);
  } else {
    delete Element.prototype.scrollIntoView;
  }
});

const START = "2026-03-29T10:00:00.000Z";

const buildTrace = ({ rootEvals = [], childEvals = [] } = {}) => [
  {
    observation_span: {
      id: "root",
      name: "root-agent",
      observation_type: "chain",
      start_time: START,
      latency_ms: 1000,
      status: "OK",
    },
    eval_scores: rootEvals,
    children: [
      {
        observation_span: {
          id: "llm",
          name: "llm-call",
          observation_type: "llm",
          start_time: START,
          latency_ms: 100,
          status: "OK",
        },
        eval_scores: childEvals,
        children: [],
      },
    ],
  },
];

const renderTree = (opts) =>
  render(
    <TraceTreeV2
      spans={buildTrace(opts)}
      selectedSpanId="root"
      onSelectSpan={vi.fn()}
    />,
  );

const icons = () =>
  screen.getAllByTestId("iconify").map((el) => el.getAttribute("data-icon"));

describe("TraceTreeV2 eval verdicts", () => {
  it("does not mark pending or choice evals as failed beside a passing eval", () => {
    renderTree({
      childEvals: [
        { eval_name: "Accuracy", score: 90 },
        {
          eval_name: "Tone",
          score: null,
          result: ["friendly"],
          status: "completed",
        },
        { eval_name: "Waiting", score: null, result: null, status: "pending" },
      ],
    });

    expect(screen.getByText("1/1")).toBeInTheDocument();
    expect(screen.queryByText("1/3")).not.toBeInTheDocument();
    expect(icons()).not.toContain("solar:shield-warning-linear");
    expect(
      icons().filter((icon) => icon === "solar:shield-check-linear"),
    ).toHaveLength(2);
  });

  it("shows a neutral shield, no count, and no root badge when no eval has a verdict", () => {
    renderTree({
      childEvals: [
        {
          eval_name: "Tone",
          score: null,
          result: ["friendly"],
          status: "completed",
        },
        { eval_name: "Waiting", score: null, status: "pending" },
      ],
    });

    expect(screen.queryByText("0/2")).not.toBeInTheDocument();
    expect(screen.queryByText("2")).not.toBeInTheDocument();
    expect(icons()).toContain("solar:shield-linear");
    expect(icons()).not.toContain("solar:shield-check-linear");
    expect(icons()).not.toContain("solar:shield-warning-linear");
  });

  it("excludes skipped and pending evals from the root roll-up total", () => {
    renderTree({
      rootEvals: [
        { eval_name: "Accuracy", score: 90 },
        { eval_name: "Skipper", score: null, status: "skipped" },
        { eval_name: "Waiting", score: null, status: "pending" },
      ],
    });

    expect(screen.getByText("1/1")).toBeInTheDocument();
    expect(screen.queryByText("1/3")).not.toBeInTheDocument();
    expect(icons()).toContain("solar:shield-check-linear");
    expect(icons()).not.toContain("solar:shield-warning-linear");
  });

  it("counts an errored eval against the root roll-up as not passed", () => {
    renderTree({
      rootEvals: [
        { eval_name: "Accuracy", score: 90 },
        { eval_name: "Broken", score: null, status: "errored" },
        {
          eval_name: "Choices",
          score: null,
          result: ["a", "b"],
          status: "completed",
        },
      ],
    });

    expect(screen.getByText("1/2")).toBeInTheDocument();
    expect(screen.queryByText("1/3")).not.toBeInTheDocument();
    expect(icons()).toContain("solar:shield-warning-linear");
  });

  it("keeps real failures and errors flagged with failure count", () => {
    renderTree({
      childEvals: [
        { eval_name: "Accuracy", score: 10 },
        { eval_name: "Broken", status: "errored" },
      ],
    });

    expect(screen.getByText("0/2")).toBeInTheDocument();
    expect(screen.getByText("2")).toBeInTheDocument();
    expect(icons()).toContain("solar:shield-warning-linear");
  });

  it("renders neutral icons and status labels in the hover tooltip for non-verdict evals", async () => {
    renderTree({
      childEvals: [
        { eval_name: "Accuracy", score: 90 },
        {
          eval_name: "Tone",
          score: null,
          result: ["friendly"],
          status: "completed",
        },
        { eval_name: "Waiting", score: null, status: "pending" },
        { eval_name: "Skipper", score: null, status: "skipped" },
      ],
    });

    const childShield = screen
      .getAllByTestId("iconify")
      .find(
        (el) =>
          el.getAttribute("data-icon") === "solar:shield-check-linear" &&
          !el.closest("span")?.textContent?.includes("1/1"),
      );
    expect(childShield).toBeTruthy();
    fireEvent.mouseOver(childShield.parentElement);

    expect(await screen.findByText("1 of 1 passed")).toBeInTheDocument();
    expect(screen.getByText("90%")).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
    expect(screen.getAllByText("—")).toHaveLength(2);

    const allIcons = icons();
    expect(
      allIcons.filter((icon) => icon === "solar:check-circle-linear"),
    ).toHaveLength(1);
    expect(
      allIcons.filter((icon) => icon === "solar:minus-circle-linear"),
    ).toHaveLength(3);
    expect(allIcons).not.toContain("solar:danger-circle-linear");
  });
});
