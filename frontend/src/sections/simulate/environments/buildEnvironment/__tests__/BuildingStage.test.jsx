import { describe, it, expect, vi, beforeAll } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";

import BuildingStage from "../building/BuildingStage";
import { logger } from "src/utils/logger";
import PanelBoundary from "../building/PanelBoundary";
import { DERIVING_LABEL, BUILDING_TABS } from "../build.constants";

// The timer-driven internals of the hero animation and the timeline are covered
// by T13 (buildingVisuals.test.jsx). Here we only care that BuildingPane wires
// the right label and pipeline through, so stub both to print their props.
vi.mock("../building/DerivingAnimation", () => ({
  default: ({ label }) => <div data-testid="deriving">{label}</div>,
}));
vi.mock("../building/PipelineChecks", () => ({
  default: ({ pipeline }) => (
    <div data-testid="checks" data-states={pipeline.map(s => s.id + ":" + s.status).join(",")}>{pipeline.filter((s) => s.status === "done").length} done</div>
  ),
}));

beforeAll(() => {
  // jsdom has no layout; the console auto-scrolls to the latest turn.
  window.HTMLElement.prototype.scrollIntoView = vi.fn();
});

const makeProgress = (over = {}) => ({
  done: [],
  running: false,
  failure: null,
  turns: [],
  send: vi.fn(),
  ...over,
});

describe("BuildingStage", () => {
  it("renders the five muted tab labels and the console", () => {
    render(<BuildingStage progress={makeProgress()} />);

    BUILDING_TABS.forEach((t) => {
      expect(screen.getByText(t.label)).toBeInTheDocument();
    });
    expect(screen.getAllByRole("tab")).toHaveLength(BUILDING_TABS.length);
    expect(screen.getByPlaceholderText("Reply to the builder…")).toBeInTheDocument();
  });

  it("drives the console from the real chat and shows Stop when a turn is in flight", () => {
    const stop = vi.fn();
    const chat = {
      turns: [{ id: "b1", role: "builder", steps: [{ id: "s1", kind: "note", text: "live from chat" }] }],
      running: false,
      send: vi.fn(),
      stop,
      inFlight: true,
      frozen: false,
    };
    render(<BuildingStage progress={makeProgress({ turns: [] })} chat={chat} />);
    expect(screen.getByText("live from chat")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Stop" }));
    expect(stop).toHaveBeenCalled();
  });

  it("keeps the collapsed rail's dot on while the builder waits on a question", () => {
    window.localStorage.setItem("simEnv.chatPane.collapsed", "true");
    try {
      const chat = { turns: [], running: false, send: vi.fn(), inFlight: false, waiting: true, frozen: false };
      const { rerender } = render(<BuildingStage progress={makeProgress()} chat={chat} />);
      expect(screen.getByTestId("chat-split-busy")).toBeInTheDocument();

      rerender(<BuildingStage progress={makeProgress()} chat={{ ...chat, waiting: false }} />);
      expect(screen.queryByTestId("chat-split-busy")).not.toBeInTheDocument();
    } finally {
      window.localStorage.removeItem("simEnv.chatPane.collapsed");
    }
  });

  it("labels the deriving hero 'understand' when nothing is done yet", () => {
    render(<BuildingStage progress={makeProgress({ done: [] })} />);
    expect(screen.getByTestId("deriving")).toHaveTextContent(DERIVING_LABEL.understand);
  });

  it("advances the label to 'build' once understand has landed", () => {
    render(<BuildingStage progress={makeProgress({ done: ["understand"] })} />);
    expect(screen.getByTestId("deriving")).toHaveTextContent(DERIVING_LABEL.build);
  });

  it("advances the label to 'scenarios' once build has landed", () => {
    render(<BuildingStage progress={makeProgress({ done: ["understand", "build"] })} />);
    expect(screen.getByTestId("deriving")).toHaveTextContent(DERIVING_LABEL.scenarios);
  });

  it("shows the loading label and seven done checks when all three milestones land", () => {
    render(
      <BuildingStage progress={makeProgress({ done: ["understand", "build", "scenarios"] })} />,
    );
    expect(screen.getByTestId("deriving")).toHaveTextContent(DERIVING_LABEL.loading);
    expect(screen.getByTestId("checks")).toHaveTextContent("7 done");
  });

  it("uses successful design tool results for the four design steps and renders the original request", () => {
    render(<BuildingStage progress={makeProgress({ done: ["scenarios"] })} design={{ requirements: "Check escalation for disputed refunds" }} conversation={{ events: [
      { kind: "tool_result", payload: { tool: "save_world" } },
      { kind: "tool_result", payload: { tool: "check_design", is_error: true } },
    ] }} />);
    expect(screen.getByText("Check escalation for disputed refunds")).toBeInTheDocument();
    expect(screen.getByTestId("checks")).toHaveAttribute("data-states", "approved:done,world:done,suite:running,sealed:pending");
  });

  it("null-guards a mid-init progress without crashing", () => {
    render(<BuildingStage progress={null} />);
    expect(screen.getByTestId("deriving")).toHaveTextContent(DERIVING_LABEL.understand);
    expect(screen.getByText(BUILDING_TABS[0].label)).toBeInTheDocument();
  });
});

describe("PanelBoundary", () => {
  it("renders the crash card when a child throws and Retry resets it", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    let crash = true;
    function Boom() {
      if (crash) throw new Error("panel exploded");
      return <div>panel recovered</div>;
    }

    render(
      <PanelBoundary>
        <Boom />
      </PanelBoundary>,
    );

    expect(screen.getByText("The right-side panel crashed")).toBeInTheDocument();

    crash = false;
    fireEvent.click(screen.getByText("Retry"));

    expect(screen.queryByText("The right-side panel crashed")).not.toBeInTheDocument();
    expect(screen.getByText("panel recovered")).toBeInTheDocument();

    spy.mockRestore();
  });

  it("reports the crash, and shows its stack only in development", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const report = vi.spyOn(logger, "error").mockImplementation(() => {});
    const Boom = () => {
      throw new Error("panel exploded");
    };
    const crash = () =>
      render(
        <PanelBoundary>
          <Boom />
        </PanelBoundary>,
      );
    try {
      const { unmount } = crash();
      expect(screen.getByText(/panel exploded/)).toHaveTextContent(/ at Boom/);
      expect(report).toHaveBeenCalledWith(
        "Build panel render failed",
        expect.objectContaining({ message: "panel exploded" }),
        { componentStack: expect.stringContaining("Boom") },
      );
      unmount();

      vi.stubEnv("DEV", false);
      crash();
      expect(screen.getByText("panel exploded")).toBeInTheDocument();
      expect(document.body).not.toHaveTextContent(/ at Boom/);
    } finally {
      vi.unstubAllEnvs();
      report.mockRestore();
      spy.mockRestore();
    }
  });
});
