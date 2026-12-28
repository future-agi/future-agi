import { beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import ScenarioTable from "../ScenarioTable";
import useSelection from "../useSelection";

const { drawn } = vi.hoisted(() => ({
  drawn: { rows: 0, headCells: 0, groupBands: 0 },
}));
// Drawn once by every scenario row, so it counts the rows that render.
vi.mock("../RecentRunsDots", () => ({
  default: () => {
    drawn.rows += 1;
    return null;
  },
}));
// Drawn once by every head cell whose column can be resized.
vi.mock("src/components/draggable-col-resizer", () => ({
  default: () => {
    drawn.headCells += 1;
    return null;
  },
}));
// Drawn once by every group's heading row.
vi.mock("src/components/tooltip/OverflowTooltip", () => ({
  default: ({ title }: { title: string }) => {
    if (title === "Refunds") drawn.groupBands += 1;
    return title;
  },
}));

const ROWS = Array.from({ length: 200 }, (_, i) => ({
  id: `scenario-${i}`,
  scenarioKey: `key-${i}`,
  number: i + 1,
  name: `Scenario ${i + 1}`,
  situation: "The caller asks for a refund.",
  expected: "The agent offers the refund.",
  lifecycle: { state: "active" },
}));
const PAGE_IDS = ROWS.map((row) => row.id);

interface PageProps {
  onOpen?: (row: { id: string }) => void;
  validatingId?: string;
}

// As the Scenarios tab renders it: every handler is a new function each time,
// and so is the list of groups.
function Page({ onOpen = () => {}, validatingId }: PageProps) {
  const selection = useSelection(ROWS.length);
  return (
    <ScenarioTable
      rows={ROWS}
      groups={[{ id: "all", label: "Refunds", rows: ROWS }]}
      selection={selection}
      pageIds={PAGE_IDS}
      onTogglePage={(checked: boolean) => selection.setPage(PAGE_IDS, checked)}
      onOpen={(row: { id: string }) => onOpen(row)}
      onHideGroup={() => {}}
      onEdit={() => {}}
      onRemove={() => {}}
      onToggleMustPass={() => {}}
      onValidateRow={() => {}}
      onArchiveRow={() => {}}
      isValidating={(row: { id: string }) => row.id === validatingId}
    />
  );
}

const renderPage = (props: PageProps = {}) => {
  const user = userEvent.setup();
  const view = render(<Page {...props} />);
  expect(drawn.rows).toBe(ROWS.length);
  expect(drawn.headCells).toBeGreaterThan(0);
  expect(drawn.groupBands).toBe(1);
  Object.assign(drawn, { rows: 0, headCells: 0, groupBands: 0 });
  return { user, view };
};

beforeEach(() => {
  Object.assign(drawn, { rows: 0, headCells: 0, groupBands: 0 });
});

describe("ScenarioTable with 200 scenarios on screen", () => {
  it("renders only the ticked scenario's row", async () => {
    const { user } = renderPage();
    const box = screen.getAllByRole("checkbox")[60];
    await user.click(box);
    expect(box).toBeChecked();
    expect(drawn).toEqual({ rows: 1, headCells: 0, groupBands: 0 });
  });

  it("renders no row when one row's menu opens", async () => {
    const { user } = renderPage();
    await user.click(
      screen.getByRole("button", { name: "More actions for Scenario 60" }),
    );
    expect(screen.getByRole("menu")).toBeInTheDocument();
    expect(drawn.rows).toBe(0);
  });

  it("renders no row when the page renders again with new handlers", () => {
    const { view } = renderPage();
    view.rerender(<Page />);
    expect(drawn.rows).toBe(0);
  });

  it("renders only the row a validation starts on", () => {
    const { view } = renderPage();
    view.rerender(<Page validatingId="scenario-7" />);
    expect(screen.getByText("Validating")).toBeInTheDocument();
    expect(drawn.rows).toBe(1);
  });

  it("opens a scenario with the handler the page passed last", async () => {
    const { user, view } = renderPage();
    const onOpen = vi.fn();
    view.rerender(<Page onOpen={onOpen} />);
    await user.click(screen.getByText("Scenario 3"));
    expect(onOpen).toHaveBeenCalledWith(ROWS[2]);
  });
});
