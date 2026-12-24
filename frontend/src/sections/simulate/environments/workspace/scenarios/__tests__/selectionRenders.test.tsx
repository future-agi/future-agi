import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "src/utils/test-utils";
import { queryScenarioFixture } from "src/api/simulate-environments/_fixtures/scenariosFixtures";
import ScenariosStep from "../ScenariosStep";
import {
  envStateFor,
  makeServerRows,
  renderWithClient,
  TEST_ENV,
} from "./scenariosTestUtils";

const rows = makeServerRows(3);
vi.mock("src/api/simulate-environments/scenarios", async (importOriginal) => ({
  ...(await importOriginal<object>()),
  listScenarios: async (_id: string, params: object) =>
    queryScenarioFixture(params, rows),
  scenarioCoverage: async () => ({
    axes: [],
    rows: [],
    columns: [],
    cells: [],
  }),
}));
vi.mock("../../../evidence/DraftImports", () => ({ default: () => null }));

const { drawn, counted } = vi.hoisted(() => {
  const drawn: Record<string, number> = {};
  const counted = (name: string) => ({
    default: () => {
      drawn[name] = (drawn[name] ?? 0) + 1;
      return null;
    },
  });
  return { drawn, counted };
});
vi.mock("../ScenarioSearchBox", () => counted("toolbar"));
vi.mock("../MustPassProtectionBar", () => counted("proof bar"));
vi.mock("../ScenarioDrawer", () => counted("scenario drawer"));
vi.mock("../TagsAndSuitesDrawer", () => counted("suites drawer"));

const NOTHING_DRAWN = {
  toolbar: 0,
  "proof bar": 0,
  "scenario drawer": 0,
  "suites drawer": 0,
};

async function openList() {
  renderWithClient(
    <ScenariosStep env={TEST_ENV} envState={envStateFor(rows)} />,
  );
  const checkboxes = () =>
    within(screen.getByRole("table")).getAllByRole("checkbox");
  await waitFor(() => expect(checkboxes()).toHaveLength(rows.length + 1));
  Object.keys(NOTHING_DRAWN).forEach((name) =>
    expect(drawn[name]).toBeGreaterThan(0),
  );
  Object.assign(drawn, NOTHING_DRAWN);
  return checkboxes();
}

beforeEach(() => {
  Object.assign(drawn, NOTHING_DRAWN);
});

describe("Scenarios tab while rows are ticked", () => {
  it("doesn't draw the toolbar, the proof bar or the closed drawers again", async () => {
    const [, first, second] = await openList();
    fireEvent.click(first);
    fireEvent.click(second);
    expect(first).toBeChecked();
    expect(second).toBeChecked();
    expect(
      screen.getByRole("button", { name: "Clear selection" }),
    ).toBeInTheDocument();
    expect(drawn).toEqual(NOTHING_DRAWN);
  });

  it("doesn't draw them again when the selection is cleared", async () => {
    const [, first] = await openList();
    fireEvent.click(first);
    fireEvent.click(screen.getByRole("button", { name: "Clear selection" }));
    expect(first).not.toBeChecked();
    expect(drawn).toEqual(NOTHING_DRAWN);
  });
});
