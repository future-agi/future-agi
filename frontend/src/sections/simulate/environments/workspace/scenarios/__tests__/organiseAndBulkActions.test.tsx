import type { ReactElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "src/utils/test-utils";

import SelectionBar from "../SelectionBar";
import BulkActionConfirmDialog from "../BulkActionConfirmDialog";
import ScenariosStep from "../ScenariosStep";
import {
  TEST_ENV,
  envStateFor,
  makeServerRows,
  renderWithClient,
} from "./scenariosTestUtils";
import { subscribeBuilderChatFocus } from "../../../buildEnvironment/console/builderChatFocusBus";
import { SCENARIO_TAGS_COPY } from "../scenarios.constants";

const enqueueSnackbarMock = vi.fn();
const closeSnackbarMock = vi.fn();

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal<typeof import("notistack")>();
  return {
    ...actual,
    enqueueSnackbar: (...args: unknown[]) => enqueueSnackbarMock(...args),
    useSnackbar: () => ({
      enqueueSnackbar: enqueueSnackbarMock,
      closeSnackbar: closeSnackbarMock,
    }),
  };
});

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      get: vi.fn(async () => ({ data: { tags: ["risk=refund"] } })),
      post: vi.fn(async () => ({ data: { changed: 2 } })),
      put: vi.fn(async () => ({ data: {} })),
      patch: vi.fn(async () => ({ data: {} })),
    },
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

const axios = (await import("src/utils/axios")).default;
const { listScenarios, amendScenarios, validateScenarios } = await import(
  "src/api/simulate-environments/scenarios"
);
const { queryScenarioFixture, resetScenarioFixture } = await import(
  "src/api/simulate-environments/_fixtures/scenariosFixtures"
);

const API_ROWS = makeServerRows(3).map((row) => ({
  ...row,
  lifecycle: {
    state: "draft",
    must_pass: false,
    sources: [],
    negative_controls: [],
  },
}));

beforeEach(() => {
  vi.clearAllMocks();
  resetScenarioFixture();
  vi.mocked(listScenarios).mockImplementation(
    async (_jobId: string, params: Record<string, unknown> = {}) => {
      const response = queryScenarioFixture(params, API_ROWS);
      return {
        ...response,
        lifecycle_counts: {
          proved: 0,
          kept_as_written: 0,
          not_proved: 3,
        },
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
    receipts: API_ROWS.map((row) => ({
      scenario: row.name,
      outcome: "applied",
      why: "",
    })),
  });
  vi.mocked(validateScenarios).mockResolvedValue({
    state: "validating",
    job_id: "val-bulk-1",
  });
});

describe("SelectionBar Organise menu and Edit in chat", () => {
  it("opens Organise menu with Tag, Must pass, Validate, and extensible Wave-2 slots", () => {
    const onTag = vi.fn();
    const onBulkMustPass = vi.fn();
    const onBulkValidate = vi.fn();
    const onSuite = vi.fn();
    const onArchive = vi.fn();
    const onPromote = vi.fn();

    render(
      <SelectionBar
        count={3}
        onClear={vi.fn()}
        onDelete={vi.fn()}
        onTag={onTag}
        onBulkMustPass={onBulkMustPass}
        onBulkValidate={onBulkValidate}
        onSuite={onSuite}
        onArchive={onArchive}
        onPromote={onPromote}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    expect(
      screen.getByRole("menuitem", { name: "Add to suite…" }),
    ).toBeInTheDocument();
    expect(screen.getByRole("menuitem", { name: "Tag…" })).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Validate" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Promote to regression" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("menuitem", { name: "Archive" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("menuitem", { name: "Mark as must-pass" }),
    ).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("menuitem", { name: "Validate" }));
    expect(onBulkValidate).toHaveBeenCalledTimes(1);
  });

  it("opens builder chat when Edit in chat is clicked", () => {
    const onFocusChat = vi.fn();
    const unsubscribe = subscribeBuilderChatFocus(onFocusChat);

    render(
      <SelectionBar
        count={2}
        onClear={vi.fn()}
        onDelete={vi.fn()}
        onEditInChat={onFocusChat}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Edit in chat" }));
    expect(onFocusChat).toHaveBeenCalledTimes(1);
    unsubscribe();
  });

  it("disables Validate in Organise when more than 50 scenarios are selected", () => {
    render(
      <SelectionBar
        count={51}
        onClear={vi.fn()}
        onDelete={vi.fn()}
        onBulkValidate={vi.fn()}
        validateBlockedReason="Select 50 or fewer scenarios to validate at once."
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    expect(
      screen.getByRole("menuitem", { name: "Validate" }),
    ).toHaveAttribute("aria-disabled", "true");
  });
});

describe("BulkActionConfirmDialog", () => {
  it("shows count, confirm button, and Copy as command action", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
    const onConfirm = vi.fn();

    render(
      <BulkActionConfirmDialog
        open
        title="Validate 3 scenarios?"
        description="Runs each proof in a test sandbox, no paid run."
        confirmLabel="Validate · 3"
        command="validate scenarios key-0, key-1, key-2"
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Copy as command" }));
    expect(writeText).toHaveBeenCalledWith(
      "validate scenarios key-0, key-1, key-2",
    );
    expect(await screen.findByText("Copied")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Validate · 3" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});

describe("ScenariosStep bulk Organise flows", () => {
  it("bulk marks must-pass through Organise with confirmation dialog", async () => {
    renderWithClient(
      <ScenariosStep
        env={TEST_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );
    await screen.findByText(API_ROWS[0].name);
    const table = screen.getByRole("table");
    fireEvent.click(within(table).getAllByRole("checkbox")[1]);
    fireEvent.click(within(table).getAllByRole("checkbox")[2]);

    fireEvent.click(screen.getByRole("button", { name: "Must pass" }));

    expect(
      screen.getByRole("button", { name: "Copy as command" }),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Mark must-pass · 2" }),
    );

    await waitFor(() => expect(amendScenarios).toHaveBeenCalledTimes(1));
    expect(amendScenarios).toHaveBeenCalledWith(TEST_ENV.id, {
      rework: false,
      changes: expect.arrayContaining([
        expect.objectContaining({
          op: "set_field",
          field: "must_pass",
          value: true,
        }),
      ]),
    });
  });

  it("bulk validates selected scenarios through Organise", async () => {
    renderWithClient(
      <ScenariosStep
        env={TEST_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );
    await screen.findByText(API_ROWS[0].name);
    const checkboxes = screen.getAllByRole("checkbox");
    const pickedKeys = [checkboxes[1], checkboxes[2]].map((checkbox) => {
      const rowText = checkbox.closest("tr")?.textContent ?? "";
      return API_ROWS.find((row) => rowText.includes(row.name))!.scenario_key;
    });
    fireEvent.click(checkboxes[1]);
    fireEvent.click(checkboxes[2]);

    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Validate" }));
    fireEvent.click(screen.getByRole("button", { name: "Validate · 2" }));

    await waitFor(() => expect(validateScenarios).toHaveBeenCalledTimes(1));
    expect(validateScenarios).toHaveBeenCalledWith(TEST_ENV.id, {
      keys: expect.arrayContaining(pickedKeys),
    });
  });

  it("shows No new version hint in BulkTagMenu and attaches Undo to the tag toast", async () => {
    renderWithClient(
      <ScenariosStep
        env={TEST_ENV}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );
    await screen.findByText(API_ROWS[0].name);
    const checkboxes = screen.getAllByRole("checkbox");
    fireEvent.click(checkboxes[1]);
    fireEvent.click(checkboxes[2]);

    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Tag…" }));

    expect(screen.getByText(/No new version/)).toBeInTheDocument();
    const newTagInput = screen.getByPlaceholderText(SCENARIO_TAGS_COPY.newTag);
    fireEvent.change(newTagInput, { target: { value: "risk=refund" } });
    fireEvent.keyDown(newTagInput, { key: "Enter" });

    await waitFor(() => expect(enqueueSnackbarMock).toHaveBeenCalled());
    const snackbarCall = enqueueSnackbarMock.mock.calls.find((call) =>
      String(call[0]).includes("risk=refund"),
    );
    expect(snackbarCall).toBeTruthy();
    const options = snackbarCall?.[1] as { action?: (key: string) => unknown };
    expect(typeof options?.action).toBe("function");

    const undoNode = options.action?.("toast-1");
    const { container } = render(undoNode as ReactElement);
    fireEvent.click(container.querySelector("button")!);
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("scenario-tags/change"),
        expect.objectContaining({ add: [], remove: ["risk=refund"] }),
      ),
    );
  });

  it("filters archived and unsaved keys before starting a suite run", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    const suite = {
      id: "suite-runnable",
      name: "Checkout gate",
      description: "",
      version: 1,
      scenario_keys: [
        API_ROWS[0].scenario_key,
        API_ROWS[1].scenario_key,
        API_ROWS[2].scenario_key,
        "missing-key",
      ],
      revs: {},
    };
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return { data: { suites: [suite] } };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });

    const mixedRows = [
      API_ROWS[0],
      {
        ...API_ROWS[1],
        lifecycle: { ...API_ROWS[1].lifecycle, state: "archived" },
      },
      {
        ...API_ROWS[2],
        draft_change: "added",
      },
    ];
    vi.mocked(listScenarios).mockImplementation(
      async (_jobId: string, params: Record<string, unknown> = {}) => ({
        ...queryScenarioFixture(params, mixedRows),
        results: mixedRows,
        total: mixedRows.length,
        total_pages: 1,
      }),
    );

    const onStartRun = vi.fn();
    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(mixedRows)}
        canRun
        onStartRun={onStartRun}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    fireEvent.click(await screen.findByRole("button", { name: /Checkout gate/ }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Run Checkout gate" }),
    );

    await waitFor(() =>
      expect(onStartRun).toHaveBeenCalledWith([API_ROWS[0].scenario_key], 1),
    );
  });

  it("shows an info notice and skips onStartRun when a suite has no runnable scenarios", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    const suite = {
      id: "suite-archived",
      name: "Archived gate",
      description: "",
      version: 1,
      scenario_keys: [API_ROWS[0].scenario_key],
      revs: {},
    };
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return { data: { suites: [suite] } };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });

    const archivedOnly = [
      {
        ...API_ROWS[0],
        lifecycle: { ...API_ROWS[0].lifecycle, state: "archived" },
      },
    ];
    vi.mocked(listScenarios).mockImplementation(
      async (_jobId: string, params: Record<string, unknown> = {}) => ({
        ...queryScenarioFixture(params, archivedOnly),
        results: archivedOnly,
        total: archivedOnly.length,
        total_pages: 1,
      }),
    );

    const onStartRun = vi.fn();
    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(archivedOnly)}
        canRun
        onStartRun={onStartRun}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    fireEvent.click(await screen.findByRole("button", { name: /Archived gate/ }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Run Archived gate" }),
    );

    await waitFor(() =>
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        expect.stringContaining("No runnable scenarios in Archived gate"),
        expect.objectContaining({ variant: "info" }),
      ),
    );
    expect(onStartRun).not.toHaveBeenCalled();
  });

  it("does not mutate the Regression suite when amendScenarios refuses must-pass promotion", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return { data: { suites: [] } };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });
    vi.mocked(amendScenarios).mockResolvedValue({
      receipts: API_ROWS.map((row) => ({
        scenario: row.name,
        outcome: "refused",
        why: "Scenario is locked by a sealed release",
      })),
    });

    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    const table = screen.getByRole("table");
    fireEvent.click(within(table).getAllByRole("checkbox")[1]);
    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Promote to regression" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Promote · 1" }));

    await waitFor(() => expect(amendScenarios).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        "Scenario is locked by a sealed release",
        expect.objectContaining({ variant: "warning" }),
      ),
    );
    const suitePosts = vi
      .mocked(axios.post)
      .mock.calls.filter(([url]) => String(url).includes("/named-suites/"));
    expect(suitePosts).toHaveLength(0);
    expect(axios.patch).not.toHaveBeenCalled();
  });

  it("aborts promote to regression before amend when merged suite would exceed 500 scenarios", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    const existingKeys = Array.from(
      { length: 500 },
      (_unused, index) => `existing-key-${index}`,
    );
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return {
          data: {
            suites: [
              {
                id: "suite-regression",
                name: "Regression",
                description: "",
                version: 1,
                scenario_keys: existingKeys,
                revs: {},
              },
            ],
          },
        };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });

    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(API_ROWS)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    const table = screen.getByRole("table");
    fireEvent.click(within(table).getAllByRole("checkbox")[1]);
    fireEvent.click(screen.getByRole("button", { name: "Organise" }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Promote to regression" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Promote · 1" }));

    await waitFor(() =>
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        expect.stringContaining("at most 500 scenarios"),
        expect.objectContaining({ variant: "error" }),
      ),
    );
    expect(amendScenarios).not.toHaveBeenCalled();
    expect(axios.patch).not.toHaveBeenCalled();
  });

  it("excludes archived and dropped scenarios when Save as suite is used with selection", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return { data: { suites: [] } };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });
    vi.mocked(axios.post).mockResolvedValue({
      data: {
        suite: {
          id: "suite-created",
          name: "Live only",
          description: "",
          version: 1,
          scenario_keys: [API_ROWS[0].scenario_key],
          revs: {},
        },
      },
    });

    const mixedRows = [
      API_ROWS[0],
      {
        ...API_ROWS[1],
        lifecycle: { ...API_ROWS[1].lifecycle, state: "archived" },
      },
      {
        ...API_ROWS[2],
        draft_change: "added",
      },
    ];
    vi.mocked(listScenarios).mockImplementation(
      async (_jobId: string, params: Record<string, unknown> = {}) => ({
        ...queryScenarioFixture(params, mixedRows),
        results: mixedRows,
        total: mixedRows.length,
        total_pages: 1,
      }),
    );

    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(mixedRows)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    const table = screen.getByRole("table");
    const checkboxes = within(table).getAllByRole("checkbox");
    fireEvent.click(checkboxes[1]);
    fireEvent.click(checkboxes[2]);

    fireEvent.click(screen.getByRole("button", { name: "New suite" }));
    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Live only" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create suite" }));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        expect.stringContaining("/named-suites/"),
        expect.objectContaining({
          name: "Live only",
          scenario_keys: [API_ROWS[0].scenario_key],
        }),
      ),
    );
  });

  it("shows an info notice and skips suite creation when Save as suite selection contains only archived scenarios", async () => {
    const versionedEnv = { ...TEST_ENV, versioning: { enabled: true } };
    vi.mocked(axios.get).mockImplementation(async (url: string) => {
      if (String(url).includes("/named-suites/")) {
        return { data: { suites: [] } };
      }
      if (String(url).includes("/evidence-imports/")) {
        return { data: [] };
      }
      return { data: { tags: [] } };
    });

    const archivedRows = [
      {
        ...API_ROWS[0],
        lifecycle: { ...API_ROWS[0].lifecycle, state: "archived" },
      },
    ];
    vi.mocked(listScenarios).mockImplementation(
      async (_jobId: string, params: Record<string, unknown> = {}) => ({
        ...queryScenarioFixture(params, archivedRows),
        results: archivedRows,
        total: archivedRows.length,
        total_pages: 1,
      }),
    );

    renderWithClient(
      <ScenariosStep
        env={versionedEnv}
        envState={envStateFor(archivedRows)}
        canRun
        onStartRun={vi.fn()}
      />,
    );

    await screen.findByText(API_ROWS[0].name);
    const table = screen.getByRole("table");
    fireEvent.click(within(table).getAllByRole("checkbox")[1]);

    fireEvent.click(screen.getByRole("button", { name: "New suite" }));
    fireEvent.change(screen.getByPlaceholderText("Refund release gate"), {
      target: { value: "Archived only" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create suite" }));

    await waitFor(() =>
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(
        "Only saved, non-archived scenarios can be added to a suite.",
        expect.objectContaining({ variant: "info" }),
      ),
    );
    const suitePosts = vi
      .mocked(axios.post)
      .mock.calls.filter(([url]) => String(url).includes("/named-suites/"));
    expect(suitePosts).toHaveLength(0);
  });
});
