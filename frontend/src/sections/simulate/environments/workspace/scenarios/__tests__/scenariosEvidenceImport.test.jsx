import { describe, it, expect, vi, beforeEach, afterAll } from "vitest";
import { configure } from "@testing-library/react";
import { screen, fireEvent, waitFor, within } from "src/utils/test-utils";

import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import ScenariosStep from "../ScenariosStep";
import { WORKSPACE_COPY } from "../../workspace.constants";
import {
  TEST_ENV,
  SERVER_ROWS,
  envStateFor,
  pickGroupBy,
  renderWithClient,
} from "./scenariosTestUtils";

// Add scenarios is the Scenarios tab's one way in. Its drawer offers the
// sources that work today, and each is picked, set up and drafted inside the
// drawer; the review then opens here as `?import=`.

configure({ asyncUtilTimeout: 5000 });
afterAll(() => configure({ asyncUtilTimeout: 1000 }));

const drawer = vi.hoisted(() => ({ props: null }));
vi.mock(
  "src/sections/simulate/environments/evidence/EvidenceReviewDrawer",
  () => ({
    default: (props) => {
      drawer.props = props;
      return (
        // Through the captured props, which the assertions read too.
        <button type="button" onClick={() => drawer.props.onClose()}>
          close review
        </button>
      );
    },
  }),
);
// The drafting view has its own tests (DraftingProgress.test.tsx and
// scenariosObserveInDrawer.test.tsx). Here it hands straight to the review.
vi.mock(
  "src/sections/simulate/environments/evidence/DraftingProgress",
  async () => {
    const { useEffect } = await import("react");
    return {
      default: function DraftingProgress({ onReview }) {
        // Once, as the drafting starts.
        // eslint-disable-next-line react-hooks/exhaustive-deps
        useEffect(() => onReview(), []);
        return null;
      },
    };
  },
);
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  useSnackbar: () => ({ enqueueSnackbar: vi.fn(), closeSnackbar: vi.fn() }),
}));
vi.mock("src/api/simulate-environments/scenarios", async () => {
  const actual = await vi.importActual(
    "src/api/simulate-environments/scenarios",
  );
  return {
    ...actual,
    listScenarios: vi.fn(),
    amendScenarios: vi.fn(),
    scenarioCoverage: vi.fn(async () => ({
      axes: [],
      per_axis: [],
      rows: [],
      columns: [],
      cells: [],
    })),
  };
});
const { listScenarios } = await import(
  "src/api/simulate-environments/scenarios"
);
const { queryScenarioFixture, resetScenarioFixture } = await import(
  "src/api/simulate-environments/_fixtures/scenariosFixtures"
);
const { default: axios } = await import("src/utils/axios");

// The hard rule: nothing navigates away while scenarios are added.
const router = vi.hoisted(() => ({ navigate: vi.fn() }));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => router.navigate,
}));
// The dataset step's production line reads the role.
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));

const IMPORT = "22222222-2222-2222-2222-222222222222";
const IMPORTS_URL = `/simulate/api/harness-environments/${TEST_ENV.id}/evidence-imports/`;

// Create answers with the import; the draft call that follows it with {}.
const mockImportPosts = () =>
  vi
    .spyOn(axios, "post")
    .mockImplementation(async (url) =>
      url === IMPORTS_URL ? { data: { id: IMPORT, cases: [] } } : { data: {} },
    );
const SUBTITLE = /Add the ones it couldn't work out from your agent/;
// The design's sources that have no working path yet.
const HIDDEN = ["Generate", "From chat", "Write one", "From a script"];

const renderAt = (search, env = TEST_ENV) => {
  window.history.pushState({}, "", `/environments/${TEST_ENV.id}${search}`);
  renderWithClient(<ScenariosStep env={env} envState={envStateFor()} />);
};

const openPanel = async () => {
  fireEvent.click(await screen.findByRole("button", { name: "Add scenarios" }));
  expect(await screen.findByText(SUBTITLE)).toBeInTheDocument();
};

// A card's accessible name is its title and then its one line.
const card = (title) =>
  screen.getByRole("button", { name: new RegExp(`^${title}`) });

beforeEach(() => {
  drawer.props = null;
  resetScenarioFixture();
  listScenarios.mockReset();
  listScenarios.mockImplementation((jobId, params) =>
    queryScenarioFixture(params, SERVER_ROWS),
  );
});

describe("ScenariosStep evidence import", () => {
  it("keeps import review available without suite validation when versioning is off", async () => {
    const draft = {
      id: IMPORT,
      source_kind: "transcript",
      status: "drafting",
      case_count: 1,
      created_at: "2026-01-01T00:00:00Z",
    };
    const get = vi.spyOn(axios, "get").mockImplementation(async (url) => ({
      data: url === IMPORTS_URL ? [draft] : {},
    }));
    listScenarios.mockImplementation((_jobId, params) => ({
      ...queryScenarioFixture(params, SERVER_ROWS),
      lifecycle_counts: { proved: 0, not_proved: 1, kept_as_written: 0 },
    }));
    renderAt("?tab=scenarios", { ...TEST_ENV, versioning: { enabled: false } });

    await screen.findByTestId("lifecycle-counts");
    expect(screen.queryByRole("button", { name: "Re-prove all" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Validate/i })).toBeNull();
    expect(screen.getByText(/requires environment versioning/i)).toBeVisible();

    fireEvent.click(await screen.findByRole("button", { name: /Needs review/ }));
    expect(await screen.findByText("1 to rewrite")).toBeVisible();
    const notice = screen.getByTestId(`needs-review-row-draft-import-${IMPORT}`);
    expect(within(notice).getByRole("button", { name: "Resume" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Validate/i })).toBeNull();
    get.mockRestore();
  });

  it("opens the review named in the URL and closes it without losing the tab", async () => {
    renderAt(`?tab=scenarios&import=${IMPORT}`);
    await waitFor(() =>
      expect(drawer.props).toMatchObject({
        envId: TEST_ENV.id,
        importId: IMPORT,
        open: true,
      }),
    );

    fireEvent.click(screen.getByRole("button", { name: "close review" }));

    await waitFor(() => expect(window.location.search).toBe("?tab=scenarios"));
    expect(screen.queryByRole("button", { name: "close review" })).toBeNull();
  });

  it.each([
    { supportsEvidenceImports: false },
    { composition: { id: "release" } },
  ])(
    "keeps evidence imports closed for an unsupported environment %j",
    async (properties) => {
      renderAt(`?tab=scenarios&import=${IMPORT}`, {
        ...TEST_ENV,
        ...properties,
      });
      expect(
        await screen.findByRole("button", { name: "Add scenarios" }),
      ).toBeDisabled();
      expect(drawer.props).toBeNull();
    },
  );

  it("opens no review without an import, and has no separate Import evidence button", async () => {
    renderAt("?tab=scenarios");
    expect(
      await screen.findByRole("button", { name: "Add scenarios" }),
    ).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Import evidence" }),
    ).toBeNull();
    expect(drawer.props).toBeNull();
  });
});

describe("ScenariosStep — Add scenarios panel", () => {
  it("offers only the sources that work today", async () => {
    renderAt("?tab=scenarios");
    await openPanel();

    expect(screen.getByText("From what already happened")).toBeInTheDocument();
    expect(card("From production")).toHaveTextContent(
      "Traces, sessions or calls",
    );
    expect(card("From an Error Feed issue")).toHaveTextContent(
      "Grouped production failures",
    );
    expect(card("From failing cases")).toHaveTextContent(
      "Variations of failed or flaky runs",
    );
    expect(card("From a dataset")).toHaveTextContent(
      "Each row becomes a draft",
    );
    expect(card("Upload transcript or file")).toHaveTextContent(
      "Transcripts, CSV or JSON",
    );
    expect(screen.queryByText("Write new")).toBeNull();
    HIDDEN.forEach((title) =>
      expect(screen.queryByText(title, { exact: true })).toBeNull(),
    );
  });

  it("closes on Cancel and refreshes open evidence imports", async () => {
    const get = vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === IMPORTS_URL) return { data: [] };
      return { data: {} };
    });
    try {
      renderAt("?tab=scenarios");
      await openPanel();

      const beforeClose = get.mock.calls.filter(
        ([url]) => url === IMPORTS_URL,
      ).length;
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

      await waitFor(() => expect(screen.queryByText(SUBTITLE)).toBeNull());
      await waitFor(() =>
        expect(
          get.mock.calls.filter(([url]) => url === IMPORTS_URL).length,
        ).toBeGreaterThan(beforeClose),
      );
    } finally {
      get.mockRestore();
    }
  });

  it("puts the open panel's one primary action in the footer, beside Cancel", async () => {
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("Upload transcript or file"));

    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(
      within(cancel.parentElement).getByRole("button", {
        name: "Add a transcript",
      }),
    ).toBeDisabled();
  });

  it("drops a ?add= hand-off that a Viewer can't act on", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    try {
      renderAt("?tab=scenarios&add=dataset&dataset=d1");

      await waitFor(() =>
        expect(window.location.search).toBe("?tab=scenarios"),
      );
      expect(screen.queryByText(SUBTITLE)).toBeNull();
    } finally {
      vi.mocked(useSimulationAccess).mockReturnValue({
        canEdit: true,
        canRun: true,
      });
    }
  });

  it("adds a transcript inside the drawer, drafts it and opens its review", async () => {
    const post = mockImportPosts();
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("Upload transcript or file"));

    // The panel opens under the tiles: the drawer stays.
    const transcript = await screen.findByLabelText("Transcript");
    expect(screen.getByText(SUBTITLE)).toBeInTheDocument();
    fireEvent.change(transcript, {
      target: { value: "User: Refund my order\nAgent: Done." },
    });
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 transcript" }),
    );
    fireEvent.click(
      await screen.findByRole("button", {
        name: "Create 1 draft",
      }),
    );

    await waitFor(() =>
      expect(drawer.props).toMatchObject({
        envId: TEST_ENV.id,
        importId: IMPORT,
        open: true,
      }),
    );
    expect(post.mock.calls.map(([url]) => url)).toEqual([
      IMPORTS_URL,
      `${IMPORTS_URL}${IMPORT}/draft/`,
    ]);
    expect(post.mock.calls[0][1]).toMatchObject({
      source_kind: "transcript",
      goal: "reproduce",
      transcripts: [expect.objectContaining({ name: "Pasted transcript" })],
    });
    expect(post.mock.calls[1][1]).toEqual({ all_pending: true });
    expect(window.location.search).toBe(`?tab=scenarios&import=${IMPORT}`);
    expect(screen.queryByLabelText("Transcript")).toBeNull();
    post.mockRestore();
  });

  it("shows a Viewer Add scenarios locked, with the reason", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: false,
      canRun: false,
    });
    renderAt("?tab=scenarios");

    const button = await screen.findByRole("button", {
      name: "Add scenarios",
    });
    expect(button).toBeDisabled();
    fireEvent.mouseOver(button.closest("span"));
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      WORKSPACE_COPY.viewer.scenarios,
    );
    vi.mocked(useSimulationAccess).mockReturnValue({
      canEdit: true,
      canRun: true,
    });
  });
});

// The hard rule for the dataset and upload tiles: each walks to Draft
// settings without leaving the environment, and any link opens a new tab.
describe("hard rule: dataset and upload", () => {
  const DATASETS_URL = "/model-hub/develops/get-datasets/";
  const TABLE_URL = "/model-hub/develops/d1/get-dataset-table/";
  // The rows of the dataset this environment already added or drafted: none.
  const IMPORTED_URL = `/simulate/api/harness-environments/${TEST_ENV.id}/evidence-sources/imported/`;
  const NONE_HELD = { data: { statuses: {}, truncated: false, limit: 2000 } };
  const TABLE = {
    table: [
      { row_id: "r1", c1: { cell_value: "Refund my order" } },
      { row_id: "r2", c1: { cell_value: "Change my address" } },
    ],
    column_config: [
      { id: "c1", name: "message", data_type: "text" },
      { id: "c2", name: "resolution", data_type: "text" },
    ],
    metadata: { total_rows: 2, dataset_name: "Support tickets" },
  };

  const mockDatasetReads = () =>
    vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === DATASETS_URL)
        return {
          data: {
            result: {
              datasets: [
                {
                  id: "d1",
                  name: "Support tickets",
                  number_of_datapoints: 2,
                  source: "build",
                },
              ],
            },
          },
        };
      if (url === TABLE_URL) return { data: { result: TABLE } };
      if (url === IMPORTED_URL) return NONE_HELD;
      throw new Error(`unexpected GET ${url}`);
    });

  // Continue waits for the read of the rows already added or drafted.
  const clickContinue = async () => {
    const next = screen.getByRole("button", { name: /^Continue with \d/ });
    await waitFor(() => expect(next).toBeEnabled());
    fireEvent.click(next);
  };

  const stayedInDrawer = () => {
    expect(router.navigate).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe(`/environments/${TEST_ENV.id}`);
    expect(screen.getByText(SUBTITLE)).toBeInTheDocument();
    document
      .querySelectorAll("a[href]")
      .forEach((link) => expect(link).toHaveAttribute("target", "_blank"));
  };

  beforeEach(() => router.navigate.mockReset());

  it("From a dataset: picks the dataset, rows and roles in the drawer", async () => {
    const get = mockDatasetReads();
    const post = mockImportPosts();
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("From a dataset"));
    fireEvent.click(
      await screen.findByRole("button", { name: /^Support tickets/ }),
    );
    fireEvent.click(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    );
    // The roles come from the column names.
    expect(
      screen.getByRole("combobox", { name: "What message becomes" }),
    ).toHaveTextContent("Caller's request");
    stayedInDrawer();

    await clickContinue();
    expect(
      await screen.findByText("1 row from Support tickets"),
    ).toBeInTheDocument();
    stayedInDrawer();

    fireEvent.click(screen.getByRole("button", { name: "Create 1 draft" }));
    await waitFor(() =>
      expect(drawer.props).toMatchObject({ importId: IMPORT, open: true }),
    );
    expect(post.mock.calls[0][1]).toMatchObject({
      source_kind: "dataset",
      dataset_id: "d1",
      ids: ["r1"],
      selected_all_rows: false,
      columns: { roles: { c1: "request", c2: "expected" } },
    });
    expect(router.navigate).not.toHaveBeenCalled();
    get.mockRestore();
    post.mockRestore();
  });

  it("Upload transcript or file: a pasted transcript is drafted from the drawer", async () => {
    const post = mockImportPosts();
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("Upload transcript or file"));
    fireEvent.change(await screen.findByLabelText("Transcript"), {
      target: { value: "Customer: Where is my parcel?\nAgent: On its way." },
    });
    stayedInDrawer();

    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 transcript" }),
    );
    expect(await screen.findByText("1 transcript")).toBeInTheDocument();
    stayedInDrawer();

    fireEvent.click(screen.getByRole("button", { name: /^Create 1 draft/ }));
    await waitFor(() =>
      expect(drawer.props).toMatchObject({ importId: IMPORT, open: true }),
    );
    expect(post.mock.calls[0][1]).toMatchObject({ source_kind: "transcript" });
    expect(router.navigate).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe(`/environments/${TEST_ENV.id}`);
    post.mockRestore();
  });

  it("Upload transcript or file, CSV / JSON: the new dataset opens in the drawer's dataset panel", async () => {
    const UPLOAD_URL = "/model-hub/develops/create-dataset-from-local-file/";
    const PROGRESS_URL = "/model-hub/develops/dataset-creation-progress/d1/";
    const get = vi.spyOn(axios, "get").mockImplementation(async (url) => {
      if (url === PROGRESS_URL)
        return {
          data: {
            result: {
              is_processing: false,
              is_completed: true,
              is_failed: false,
            },
          },
        };
      if (url === TABLE_URL) return { data: { result: TABLE } };
      if (url === DATASETS_URL) return { data: { result: { datasets: [] } } };
      if (url === IMPORTED_URL) return NONE_HELD;
      throw new Error(`unexpected GET ${url}`);
    });
    const post = vi
      .spyOn(axios, "post")
      .mockImplementation(async (url) =>
        url === UPLOAD_URL
          ? { data: { result: { dataset_id: "d1" } } }
          : url === IMPORTS_URL
            ? { data: { id: IMPORT, cases: [] } }
            : { data: {} },
      );
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("Upload transcript or file"));
    fireEvent.click(screen.getByRole("button", { name: "CSV / JSON" }));
    const csv = Object.assign(
      new File(["message\nRefund my order\n"], "tickets.csv", {
        type: "text/csv",
      }),
      { text: async () => "message\nRefund my order\n" },
    );
    fireEvent.change(document.querySelector('input[type="file"]'), {
      target: { files: [csv] },
    });

    // The dataset panel takes over, in the drawer, with every row ticked. The
    // upload's progress is asked every 2 s, so this waits past the default.
    await waitFor(
      () =>
        expect(card("From a dataset")).toHaveAttribute("aria-pressed", "true"),
      { timeout: 15_000 },
    );
    expect(
      await screen.findByRole("checkbox", { name: "Pick row 1" }),
    ).toBeChecked();
    stayedInDrawer();

    await clickContinue();
    fireEvent.click(
      await screen.findByRole("button", { name: "Create 2 drafts" }),
    );
    await waitFor(() =>
      expect(drawer.props).toMatchObject({ importId: IMPORT, open: true }),
    );
    expect(
      post.mock.calls.find(([url]) => url === IMPORTS_URL)[1],
    ).toMatchObject({
      source_kind: "dataset",
      dataset_id: "d1",
      selected_all_rows: true,
    });
    expect(router.navigate).not.toHaveBeenCalled();
    get.mockRestore();
    post.mockRestore();
  });

  it("the Datasets page shortcut lands in the drawer with its rows ticked, and drafts there", async () => {
    const get = mockDatasetReads();
    const post = mockImportPosts();
    // What CreateEnvironmentTestDialog's navigate writes: `?add=` and the
    // picked rows in router state.
    window.history.pushState(
      {
        usr: { source: "dataset", row_ids: ["r2"], selected_all_rows: false },
        key: "handoff",
        idx: 0,
      },
      "",
      `/environments/${TEST_ENV.id}?tab=scenarios&add=dataset&dataset=d1`,
    );
    renderWithClient(<ScenariosStep env={TEST_ENV} envState={envStateFor()} />);

    expect(await screen.findByText(SUBTITLE)).toBeInTheDocument();
    expect(card("From a dataset")).toHaveAttribute("aria-pressed", "true");
    expect(
      await screen.findByRole("checkbox", { name: "Pick row 2" }),
    ).toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Pick row 1" }),
    ).not.toBeChecked();
    stayedInDrawer();

    await clickContinue();
    fireEvent.click(
      await screen.findByRole("button", { name: "Create 1 draft" }),
    );
    await waitFor(() =>
      expect(drawer.props).toMatchObject({ importId: IMPORT, open: true }),
    );
    expect(post.mock.calls[0][1]).toMatchObject({ ids: ["r2"] });
    expect(router.navigate).not.toHaveBeenCalled();
    get.mockRestore();
    post.mockRestore();
  });

  it("an empty workspace's dataset panel opens the upload tile, not Datasets", async () => {
    const get = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: { result: { datasets: [] } } });
    renderAt("?tab=scenarios");
    await openPanel();

    fireEvent.click(card("From a dataset"));
    fireEvent.click(
      await screen.findByRole("button", { name: "Upload a CSV or JSON" }),
    );

    expect(card("Upload transcript or file")).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(
      screen.getByRole("button", { name: "CSV / JSON", pressed: true }),
    ).toBeInTheDocument();
    stayedInDrawer();
    get.mockRestore();
  });
});

// The Suite and Tags an import gives its scenarios group the list. The
// groupings are the server's, so the toolbar offers them as they come.
describe("Group by Suite and Tag", () => {
  it("offers the server's Suite and Tag groupings and asks for one", async () => {
    listScenarios.mockImplementation(async (jobId, params) => ({
      ...(await queryScenarioFixture(params, SERVER_ROWS)),
      groupings: [
        { value: "", label: "No grouping" },
        { value: "suite", label: "Suite" },
        { value: "tag", label: "Tag" },
      ],
    }));
    renderAt("?tab=scenarios");
    await screen.findByRole("table");

    fireEvent.click(await screen.findByRole("button", { name: /^Group by/ }));
    expect(
      screen.getAllByRole("menuitemradio").map((one) => one.textContent),
    ).toEqual(["Suite", "Tag", "No grouping"]);
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    pickGroupBy("Tag");

    await waitFor(() =>
      expect(listScenarios).toHaveBeenLastCalledWith(
        expect.anything(),
        expect.objectContaining({ group_by: "tag" }),
        { signal: expect.any(AbortSignal) },
      ),
    );
  });
});
