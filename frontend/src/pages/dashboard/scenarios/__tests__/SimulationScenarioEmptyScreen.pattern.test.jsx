import { describe, it, expect, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SimulationScenarioEmptyScreen from "../SimulationScenarioEmptyScreen";
import EmptyLayout from "src/components/EmptyLayout/EmptyLayout";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <i data-icon={icon} />,
}));

// The Agents list's first-run state is EmptyLayout: an icon tile, one title,
// one sentence, the primary action and one quiet link. Scenarios matches it.
describe("Scenarios empty screen follows the shared empty pattern", () => {
  it("has an icon tile, one title, one sentence and one Add scenario", () => {
    const { container } = render(<SimulationScenarioEmptyScreen underHeader />);
    expect(screen.getByText("No scenarios yet")).toBeVisible();
    expect(
      screen.getByText(
        "Add one to give your agent conversations to be tested on.",
      ),
    ).toBeVisible();
    expect(
      screen.getAllByRole("button", { name: "Add scenario" }),
    ).toHaveLength(1);
    // EmptyLayout's 40 px icon tile, as on the Agents list.
    const tiles = [...container.querySelectorAll("div")].filter((d) => {
      const s = getComputedStyle(d);
      return s.width === "40px" && s.height === "40px";
    });
    expect(tiles.length).toBeGreaterThan(0);
  });

  it("keeps the numbered steps, one per instruction", () => {
    render(<SimulationScenarioEmptyScreen underHeader />);
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
  });

  it("offers one docs entry: the page header's, not a second Docs link here", () => {
    render(<SimulationScenarioEmptyScreen underHeader />);
    expect(screen.queryByRole("link", { name: /docs/i })).toBeNull();
    expect(screen.queryByText(/For more instructions/)).toBeNull();
  });

  it("draws Watch how it works in the shared link style", () => {
    render(
      <div>
        <EmptyLayout
          title="x"
          link="https://example.com"
          linkText="Read the docs"
        />
        <SimulationScenarioEmptyScreen underHeader />
      </div>,
    );
    const docs = getComputedStyle(
      screen.getByRole("link", { name: /Read the docs/ }),
    );
    const watch = getComputedStyle(
      screen.getByRole("button", { name: /Watch how it works/ }),
    );
    expect(watch.color).toBe(docs.color);
    expect(watch.fontSize).toBe(docs.fontSize);
    expect(watch.textDecoration).toBe(docs.textDecoration);
  });
});
