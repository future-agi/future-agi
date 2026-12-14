import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";

import { scenarioFromApi } from "src/api/simulate-environments/scenarios";
import MustPassButton from "../MustPassButton";
import ScenarioRowMenu from "../ScenarioRowMenu";
import ScenarioTable from "../ScenarioTable";
import ScenariosStep from "../ScenariosStep";
import {
  TEST_ENV,
  envStateFor,
  makeServerRows,
  renderWithClient,
} from "./scenariosTestUtils";

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal<typeof import("notistack")>();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn(), closeSnackbar: vi.fn() }),
  };
});

vi.mock("src/api/simulate-environments/scenarios", async () => {
  const actual = await vi.importActual<
    typeof import("src/api/simulate-environments/scenarios")
  >("src/api/simulate-environments/scenarios");
  return {
    ...actual,
    listScenarios: vi.fn(),
    amendScenarios: vi.fn(),
    validateScenarios: vi.fn(),
    archiveScenario: vi.fn(),
    restoreScenario: vi.fn(),
    getRunningScenarioValidation: vi.fn(async () => ({ job_id: null })),
    scenarioCoverage: vi.fn(async () => ({
      axes: [],
      per_axis: [],
      rows: [],
      columns: [],
      cells: [],
    })),
  };
});

const {
  listScenarios,
  amendScenarios,
  validateScenarios,
  archiveScenario,
} = await import("src/api/simulate-environments/scenarios");
const { queryScenarioFixture, resetScenarioFixture } = await import(
  "src/api/simulate-environments/_fixtures/scenariosFixtures"
);

const API_ROWS = makeServerRows(2).map((row, index) => ({
  ...row,
  lifecycle: {
    state: index === 0 ? "active" : "draft",
    must_pass: index === 0,
    sources: [],
    negative_controls: [],
  },
}));
const MAPPED_ROWS = API_ROWS.map(scenarioFromApi);

beforeEach(() => {
  vi.clearAllMocks();
  resetScenarioFixture();
  vi.mocked(listScenarios).mockImplementation(
    async (_jobId: string, params: Record<string, unknown> = {}) => {
      const response = queryScenarioFixture(params, API_ROWS);
      return {
        ...response,
        scenario_editing: {
          ...response.scenario_editing,
          editable_fields: [
            ...(response.scenario_editing?.editable_fields || []),
            "must_pass",
          ],
        },
      };
    },
  );
  vi.mocked(amendScenarios).mockResolvedValue({
    receipts: [{ scenario: API_ROWS[1].name, outcome: "applied", why: "" }],
  });
  vi.mocked(validateScenarios).mockResolvedValue({ state: "validating", job_id: "val-1" });
  vi.mocked(archiveScenario).mockResolvedValue({
    scenario_key: API_ROWS[0].scenario_key,
    lifecycle: { ...API_ROWS[0].lifecycle, state: "archived" },
  });
});

describe("MustPassButton", () => {
  it("renders marked and unmarked states and invokes onToggle", () => {
    const onToggle = vi.fn();
    const { rerender } = render(
      <MustPassButton
        active={false}
        scenarioName="refund_lost"
        onToggle={onToggle}
      />,
    );
    const button = screen.getByRole("button", {
      name: "Mark refund_lost as must pass",
    });
    expect(button).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalledTimes(1);

    rerender(
      <MustPassButton active scenarioName="refund_lost" onToggle={onToggle} />,
    );
    const markedButton = screen.getByRole("button", {
      name: "Remove must pass from refund_lost",
    });
    expect(markedButton).toHaveAttribute("aria-pressed", "true");
  });

  it("disables the toggle when locked", () => {
    render(
      <MustPassButton
        active={false}
        scenarioName="refund_lost"
        disabled
        disabledReason="Fork this environment to edit."
        onToggle={vi.fn()}
      />,
    );
    expect(
      screen.getByRole("button", { name: "Mark refund_lost as must pass" }),
    ).toBeDisabled();
  });

  it("renders ringed pill variant with and without visible label", () => {
    const onToggle = vi.fn();
    const { rerender } = render(
      <MustPassButton
        variant="pill"
        active
        scenarioName="refund_lost"
        onToggle={onToggle}
      />,
    );
    const labelled = screen.getByRole("button", {
      name: "Remove must pass from refund_lost",
    });
    expect(labelled).toHaveAttribute("aria-pressed", "true");
    expect(labelled).toHaveTextContent("Must pass");
    fireEvent.click(labelled);
    expect(onToggle).toHaveBeenCalledTimes(1);

    rerender(
      <MustPassButton
        variant="pill"
        showLabel={false}
        active={false}
        scenarioName="refund_lost"
        onToggle={onToggle}
      />,
    );
    const iconOnlyPill = screen.getByRole("button", {
      name: "Mark refund_lost as must pass",
    });
    expect(iconOnlyPill).toHaveAttribute("aria-pressed", "false");
    expect(iconOnlyPill).toHaveTextContent("");
  });
});

describe("ScenarioRowMenu", () => {
  it("opens the kebab menu with Edit, Must pass, Validate (draft), Archive, and Remove actions", () => {
    const onEdit = vi.fn();
    const onToggleMustPass = vi.fn();
    const onValidate = vi.fn();
    const onArchive = vi.fn();
    const onRemove = vi.fn();
    const draftRow = scenarioFromApi({
      ...API_ROWS[0],
      lifecycle: { ...API_ROWS[0].lifecycle, state: "draft" },
    });

    render(
      <ScenarioRowMenu
        row={draftRow}
        onEdit={onEdit}
        onToggleMustPass={onToggleMustPass}
        onValidate={onValidate}
        onArchive={onArchive}
        onRemove={onRemove}
      />,
    );

    const trigger = screen.getByRole("button", {
      name: `More actions for ${MAPPED_ROWS[0].name}`,
    });
    fireEvent.click(trigger);

    expect(
      screen.getByRole("menuitem", { name: "Edit scenario" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Remove must pass" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Validate" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Archive…" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Remove from environment" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("menuitem", { name: "Validate" }));
    expect(onValidate).toHaveBeenCalledWith(draftRow);
  });

  it("shows Restore instead of Archive and disables Remove for an archived row", () => {
    const archivedRow = scenarioFromApi({
      ...API_ROWS[0],
      lifecycle: { ...API_ROWS[0].lifecycle, state: "archived" },
    });
    render(
      <ScenarioRowMenu
        row={archivedRow}
        onEdit={vi.fn()}
        onToggleMustPass={vi.fn()}
        onArchive={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    fireEvent.click(
      screen.getByRole("button", {
        name: `More actions for ${archivedRow.name}`,
      }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Restore" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Remove from environment" }),
    ).toHaveAttribute("aria-disabled", "true");
  });
});

describe("ScenarioTable Must pass column and kebab menu", () => {
  it("renders Must pass column header, toggles must_pass inline, and opens row kebab menu", () => {
    const onToggleMustPass = vi.fn();
    const onEdit = vi.fn();
    render(
      <ScenarioTable
        rows={MAPPED_ROWS}
        selectedIds={[]}
        onSelectionChange={vi.fn()}
        onEdit={onEdit}
        onRemove={vi.fn()}
        onToggleMustPass={onToggleMustPass}
      />,
    );

    expect(
      screen.getByRole("columnheader", { name: "Must pass" }),
    ).toBeInTheDocument();

    const shieldButton = screen.getByRole("button", {
      name: `Mark ${MAPPED_ROWS[1].name} as must pass`,
    });
    fireEvent.click(shieldButton);
    expect(onToggleMustPass).toHaveBeenCalledWith(MAPPED_ROWS[1]);

    fireEvent.click(
      screen.getByRole("button", {
        name: `More actions for ${MAPPED_ROWS[0].name}`,
      }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Edit scenario" }));
    expect(onEdit).toHaveBeenCalledWith(MAPPED_ROWS[0]);
  });
});

describe("ScenariosStep must_pass inline amend", () => {
  it("sends amendScenarios with must_pass and rework:false when shield is toggled", async () => {
    renderWithClient(
      <ScenariosStep
        env={TEST_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );
    await screen.findByText(API_ROWS[1].name);
    const shieldButton = screen.getByRole("button", {
      name: `Mark ${API_ROWS[1].name} as must pass`,
    });
    fireEvent.click(shieldButton);

    await waitFor(() => expect(amendScenarios).toHaveBeenCalledTimes(1));
    expect(amendScenarios).toHaveBeenCalledWith(TEST_ENV.id, {
      rework: false,
      changes: [
        {
          op: "set_field",
          scenario: API_ROWS[1].name,
          field: "must_pass",
          value: true,
        },
      ],
    });
  });
});
