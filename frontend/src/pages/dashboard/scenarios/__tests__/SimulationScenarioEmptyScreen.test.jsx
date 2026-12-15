import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import SimulationScenarioEmptyScreen from "../SimulationScenarioEmptyScreen";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const LOOM_URL = "https://www.loom.com/embed/f13e7911fb5c4ec583c72dc20acbc83a";
const VIDEO_TITLE = "How to create scenarios";

// The empty Scenarios screen is compact: one sentence, one Add scenario and a
// quiet link that opens the how-to video only on request.
describe("Scenarios empty screen", () => {
  it("shows no video panel until asked", () => {
    const { container } = render(<SimulationScenarioEmptyScreen underHeader />);
    expect(screen.queryByRole("group", { name: VIDEO_TITLE })).toBeNull();
    expect(
      screen.queryByRole("button", { name: "Load external content" }),
    ).toBeNull();
    expect(container.querySelector("iframe")).toBeNull();
  });

  it("has one sentence, one Add scenario and the numbered steps", () => {
    render(<SimulationScenarioEmptyScreen underHeader />);
    expect(
      screen.getAllByRole("button", { name: "Add scenario" }),
    ).toHaveLength(1);
    expect(
      screen.getByText("No scenarios yet", { exact: false }),
    ).toBeVisible();
    expect(screen.getByText("Define scenario details")).toBeVisible();
    expect(screen.getByText("Add personas and inputs")).toBeVisible();
  });

  it("keeps the last word of the sentence with its neighbour", () => {
    render(<SimulationScenarioEmptyScreen underHeader />);
    const sentence = screen.getByText(
      (_, el) =>
        el.tagName === "P" &&
        el.textContent.includes("conversations to be tested\u00a0on."),
    );
    expect(sentence).toBeVisible();
  });

  it("opens the video on demand from a Watch how it works link", () => {
    const { container } = render(<SimulationScenarioEmptyScreen underHeader />);
    fireEvent.click(screen.getByRole("button", { name: "Watch how it works" }));
    expect(
      screen.getByRole("group", { name: VIDEO_TITLE }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Knowledge Base")).toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Load external content" }),
    );
    const frame = container.ownerDocument.querySelector("iframe");
    expect(frame).toHaveAttribute("src", LOOM_URL);
    expect(frame).toHaveAttribute("title", VIDEO_TITLE);
  });
});
