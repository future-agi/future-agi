import { describe, it, expect, vi, beforeEach, afterAll } from "vitest";
import { configure } from "@testing-library/react";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "src/utils/test-utils";

// Heavy ScenariosStep render — give async utils headroom so these assertions
// stay load-stable under full-suite parallelism.
configure({ asyncUtilTimeout: 5000 });
afterAll(() => configure({ asyncUtilTimeout: 1000 }));

import ScenariosStep from "../ScenariosStep";
import {
  TEST_ENV,
  SERVER_ROWS,
  envStateFor,
  renderWithClient,
} from "./scenariosTestUtils";

// The list reads the server (fixtures) source.
vi.mock("src/api/simulate-environments/scenarios", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/scenarios",
  );
  return {
    ...actual,
    listScenarios: vi.fn(),
    amendScenarios: vi.fn(),
    // Mock coverage too so CoverageMatrix does not fire a real (failing) request
    // that spams the axios auth-redirect interceptor on every render.
    scenarioCoverage: vi.fn(async () => ({
      axes: [],
      per_axis: [],
      rows: [],
      columns: [],
      cells: [],
    })),
  };
});
const { listScenarios, amendScenarios } = await import(
  "src/api/simulate-environments/scenarios"
);
const { queryScenarioFixture, resetScenarioFixture } = await import(
  "src/api/simulate-environments/_fixtures/scenariosFixtures"
);

// The first displayed row (default goal-grouped view) — the one the edit pencil
// opens.
const firstRow = () => queryScenarioFixture({ limit: 25 }).results[0];

const renderStep = () =>
  renderWithClient(<ScenariosStep env={TEST_ENV} envState={envStateFor()} />);

beforeEach(() => {
  resetScenarioFixture();
  listScenarios.mockReset();
  listScenarios.mockImplementation((jobId, params) =>
    queryScenarioFixture(params, SERVER_ROWS),
  );
  amendScenarios.mockReset();
  amendScenarios.mockResolvedValue({ receipts: [] });
});

describe("ScenariosStep — edit", () => {
  it("enables the per-row action menu", async () => {
    renderStep();
    await screen.findByRole("table");
    const menus = screen.getAllByRole("button", {
      name: /^More actions for /,
    });
    expect(menus[0]).toBeEnabled();
  });

  it("opens the editor prefilled, gates read-only fields, and amends the changed editable field", async () => {
    renderStep();
    await screen.findByRole("table");
    const row = firstRow();
    fireEvent.click(
      screen.getAllByRole("button", { name: /^More actions for / })[0],
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit scenario" }));

    // Name, Use case, and Branch render as read-only identity rows above
    // "Directly editable" rather than editable inputs.
    const identitySummary = screen.getByTestId("scenario-identity-summary");
    expect(within(identitySummary).getByText(row.name)).toBeInTheDocument();
    expect(
      screen.queryByLabelText("Name", { selector: "input" }),
    ).toBeNull();

    // "Passes when" (tests) IS editable; the save enables only after a change.
    const passesWhen = screen.getByLabelText("Passes when");
    expect(passesWhen).toBeEnabled();
    expect(passesWhen).toHaveValue(row.tests);

    const saveBtn = screen.getByRole("button", { name: "Save scenario" });
    expect(saveBtn).toBeDisabled();

    fireEvent.change(passesWhen, {
      target: { value: "Passes when it books the ride." },
    });
    expect(saveBtn).toBeEnabled();
    fireEvent.click(saveBtn);

    await waitFor(() => expect(amendScenarios).toHaveBeenCalledTimes(1));
    // tests is descriptive, so the amend does not force a re-proof.
    expect(amendScenarios).toHaveBeenCalledWith("job-test", {
      rework: false,
      changes: [
        {
          op: "set_field",
          scenario: row.name,
          field: "tests",
          value: "Passes when it books the ride.",
        },
      ],
    });
  });
});

describe("ScenarioEditor persona choices", () => {
  it("offers the server's choices for a persona field and keeps the current value", async () => {
    const { default: ScenarioEditor } = await import("../ScenarioEditor");
    const onSave = vi.fn().mockResolvedValue({ refused: [], failed: false });
    render(
      <ScenarioEditor
        open
        onClose={() => {}}
        onSave={onSave}
        row={{
          id: "r1",
          name: "s1",
          _raw: { persona: { accent: "Scottish", languages: ["English"] } },
        }}
        scenarioEditing={{
          editable_fields: ["tests"],
          persona_fields: ["accent", "languages"],
          persona_choices: {
            accent: ["American", "Indian"],
            languages: ["English", "Hindi"],
          },
          rework_fields: ["accent", "languages"],
        }}
      />,
    );
    fireEvent.mouseDown(screen.getByLabelText("Accent"));
    expect(
      await screen.findByRole("option", { name: "Indian" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("option", { name: "Scottish" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Indian" }));
    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(onSave.mock.calls[0][0].changes).toEqual([
      { op: "set_persona", scenario: "s1", persona: { accent: "Indian" } },
    ]);
  });
});
