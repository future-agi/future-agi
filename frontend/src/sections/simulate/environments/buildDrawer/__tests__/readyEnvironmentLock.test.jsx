import { describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent } from "src/utils/test-utils";
import { readyEnvironmentFrom } from "../readyEnvironments";
import ReadyEnvironmentCard from "../starts/ReadyEnvironmentCard";

const world = {
  id: "retail",
  name: "Retail",
  typeLabel: "Chat",
  tagline: "Resolve order issues and eligible returns",
  scenarioCount: 100,
  lock: { train: 70, test: 30 },
};

describe("ready release lock cards", () => {
  it("shows published counts and both entry points without claiming RL access", () => {
    const open = vi.fn();
    render(<ReadyEnvironmentCard world={world} onOpen={open} />);
    expect(
      screen.getByText("100 tasks · Train 70 · Test 30 · Locked"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/RL access/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Use with my agent" }));
    expect(open).toHaveBeenLastCalledWith(world, "start");
    fireEvent.click(screen.getByRole("button", { name: "Customize" }));
    expect(open).toHaveBeenLastCalledWith(world, "customize");
  });
  it.each([
    [undefined, "Not locked"],
    ["retail", "Unlocked copy"],
  ])(
    "does not invent split counts for an unlocked release (%s)",
    (copyOf, label) => {
      render(
        <ReadyEnvironmentCard
          world={{ ...world, lock: null, copyOf }}
          onOpen={vi.fn()}
        />,
      );
      expect(screen.getByText(`100 tasks · ${label}`)).toBeInTheDocument();
      expect(screen.queryByText(/Train/)).not.toBeInTheDocument();
    },
  );
});

it.each([null, { train: 70, test: 30 }])(
  "uses the latest suite revision and its own lock (%s)",
  (lock) => {
    const release = {
      id: "retail",
      name: "retail",
      tools: [],
      suites: [
        {
          id: "old",
          name: "retail_base",
          scenario_count: 20,
          lock: { train: 14, test: 6 },
        },
        { id: "latest", name: "retail_base", scenario_count: 100, lock },
      ],
    };
    const actual = readyEnvironmentFrom(release);
    expect(actual.suite.id).toBe("latest");
    expect(actual.scenarioCount).toBe(100);
    expect(actual.lock).toBe(lock);
  },
);
