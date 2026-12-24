import type { ComponentProps } from "react";
import { act } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import {
  clearScenarioSelection,
  publishScenarioSelection,
} from "../../../buildEnvironment/console/scenarioSelectionBus";
import LiveHeader from "../LiveHeader";

const { drawn } = vi.hoisted(() => ({ drawn: { header: 0 } }));
vi.mock("../../WorkspaceHeader", () => ({
  default: ({ selectionActive }: { selectionActive: boolean }) => {
    drawn.header += 1;
    return selectionActive ? "Rows are ticked" : "Nothing is ticked";
  },
}));

const PROPS = {} as ComponentProps<typeof LiveHeader>;
const tick = (...ids: string[]) =>
  act(() => publishScenarioSelection({ ids, rows: [] }));

afterEach(() => act(() => clearScenarioSelection()));

describe("LiveHeader while scenarios are ticked", () => {
  it("draws the header for the first tick and the last clear only", () => {
    render(<LiveHeader {...PROPS} />);
    tick("scenario-1");
    expect(screen.getByText("Rows are ticked")).toBeInTheDocument();
    drawn.header = 0;

    tick("scenario-1", "scenario-2");
    tick("scenario-2");
    expect(drawn.header).toBe(0);

    tick();
    expect(screen.getByText("Nothing is ticked")).toBeInTheDocument();
    expect(drawn.header).toBe(1);
  });

  it("counts a selection of every matching scenario, which has no ids", () => {
    render(<LiveHeader {...PROPS} />);
    act(() =>
      publishScenarioSelection({ ids: [], rows: [], count: 40, all: true }),
    );
    expect(screen.getByText("Rows are ticked")).toBeInTheDocument();
  });
});
