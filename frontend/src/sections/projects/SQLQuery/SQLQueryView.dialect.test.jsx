import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import SQLQueryView from "./SQLQueryView";
import { sqlApi } from "./api";
import { INITIAL_ATQL } from "./atqlTemplates";

const editorState = vi.hoisted(() => ({
  props: null,
  provider: null,
  selector: null,
  instance: null,
  languages: [],
  disposed: [],
}));
// The editor's props are the contract here: one model path, language and theme
// per dialect, and an accessible name that says which one is being edited.
vi.mock("@monaco-editor/react", () => ({
  default: function MonacoMock(props) {
    editorState.props = props;
    React.useEffect(() => {
      const model = {
        getValue: () => editorState.props.value,
        getOffsetAt: ({ column }) => column - 1,
        getPositionAt: (offset) => ({ lineNumber: 1, column: offset + 1 }),
      };
      const instance = {
        getSelection: () => "selection",
        executeEdits: vi.fn(),
        focus: vi.fn(),
        pushUndoStop: vi.fn(),
        getModel: () => model,
        addAction: () => ({ dispose: vi.fn() }),
      };
      const monaco = {
        KeyMod: { CtrlCmd: 2048 },
        KeyCode: { Enter: 3 },
        Uri: { parse: (path) => path },
        editor: {
          defineTheme: vi.fn(),
          getModel: (path) => ({
            dispose: () => editorState.disposed.push(path),
          }),
        },
        languages: {
          CompletionItemKind: { Class: 1, Field: 2, Keyword: 3, Function: 4 },
          CompletionItemInsertTextRule: { InsertAsSnippet: 4 },
          getLanguages: () => editorState.languages,
          register: (language) => editorState.languages.push(language),
          setMonarchTokensProvider: vi.fn(),
          setLanguageConfiguration: vi.fn(),
          registerCompletionItemProvider: (selector, provider) => {
            Object.assign(editorState, { selector, provider });
            return { dispose: vi.fn() };
          },
        },
      };
      editorState.instance = instance;
      editorState.model = model;
      editorState.props.beforeMount(monaco);
      editorState.props.onMount(instance, monaco);
    }, []);
    return (
      <textarea
        aria-label={props.options.ariaLabel}
        value={props.value}
        onChange={(event) => props.onChange(event.target.value)}
      />
    );
  },
}));
vi.mock("src/hooks/useDashboards", () => ({
  useDashboardList: () => ({ data: [] }),
}));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("./api", () => ({
  errorMessage: (error) => error.message,
  sqlApi: Object.fromEntries(
    [
      "catalog",
      "saved",
      "save",
      "update",
      "run",
      "runSaved",
      "estimate",
      "getSaved",
      "history",
      "result",
      "cancel",
      "remove",
      "addWidget",
    ].map((name) => [name, vi.fn()]),
  ),
}));

const TRACE = "4bf92f3577b34da6a3ce929d0e0e4736";
const SQL_EXAMPLE = {
  id: "cost",
  title: "Cost by model",
  description: "Cost per model.",
  sql: "SELECT model, sum(cost) FROM spans GROUP BY model",
  datasets: ["spans"],
};
const schema = {
  version: 1,
  can_save: true,
  datasets: [
    {
      name: "spans",
      description: "Project spans",
      columns: [{ name: "trace_id", type: "String" }],
    },
  ],
  examples: [SQL_EXAMPLE],
};
const savedQuery = (values) => ({
  id: "saved",
  name: "Saved query",
  sql: "SELECT count() FROM spans",
  window_hours: 24,
  chart: { type: "table" },
  visibility: "project",
  is_owner: true,
  can_manage: true,
  ...values,
});
const treeJob = {
  id: "tree",
  state: "succeeded",
  dialect: "atql",
  sql: `SHOW TREE '${TRACE}'`,
  result: {
    dialect: "atql",
    columns: [
      { name: "trace_id", type: "String" },
      { name: "spans", type: "Int64" },
    ],
    rows: [[TRACE, 3]],
    row_count: 1,
    elapsed_ms: 4,
    text: "agent.run  812ms\n└─ llm.chat  640ms",
    detail: { trace_id: TRACE, span_count: 3 },
  },
};

async function renderPage(url = "/observe/project/query") {
  const view = render(
    <ThemeProvider theme={createTheme()}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/observe/:observeId/query" element={<SQLQueryView />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  );
  await screen.findByRole("button", { name: "Insert dataset spans" });
  return view;
}
const editor = () => screen.getByRole("textbox", { name: /query editor$/ });
const type = (value) => fireEvent.change(editor(), { target: { value } });
const choose = (dialect) =>
  fireEvent.click(screen.getByRole("tab", { name: dialect, exact: true }));
const click = (name) =>
  fireEvent.click(screen.getByRole("button", { name, exact: true }));
const openLibrary = (name) =>
  fireEvent.click(screen.getByRole("tab", { name, exact: true }));
const undo = () => {
  const { action } = enqueueSnackbar.mock.calls.at(-1)[1];
  render(action("snack"));
  click("Undo");
};

beforeEach(() => {
  vi.clearAllMocks();
  editorState.languages = [];
  editorState.disposed = [];
  sqlApi.catalog.mockResolvedValue(schema);
  sqlApi.saved.mockResolvedValue({ items: [], has_more: false });
  sqlApi.estimate.mockResolvedValue({ status: "unavailable", sources: [] });
});

describe("SQL and ATQL switcher", () => {
  it("keeps a separate draft for each dialect across switches", async () => {
    await renderPage();
    expect(
      within(screen.getByRole("tablist", { name: "Query language" }))
        .getAllByRole("tab")
        .map((tab) => tab.textContent),
    ).toEqual(["SQL", "ATQL"]);
    type("SELECT 1 -- unsaved SQL");
    choose("ATQL");
    expect(editor()).toHaveValue(INITIAL_ATQL);
    type("SHOW TREE 'unsaved ATQL'");
    choose("SQL");
    expect(editor()).toHaveValue("SELECT 1 -- unsaved SQL");
    choose("ATQL");
    expect(editor()).toHaveValue("SHOW TREE 'unsaved ATQL'");
  });

  it("gives each dialect its own editor model, language, theme and name", async () => {
    await renderPage();
    expect(editorState.languages).toEqual([{ id: "traject-atql" }]);
    expect(editorState.props).toMatchObject({
      path: "sql-bench/project/sql",
      language: "sql",
      theme: "light",
    });
    expect(editor()).toHaveAccessibleName("SQL query editor");
    expect(
      screen.getByText("Read-only TrajectDB SQL · Project scoped"),
    ).toBeVisible();
    const { instance } = editorState;
    choose("ATQL");
    expect(editorState.props).toMatchObject({
      path: "sql-bench/project/atql",
      language: "traject-atql",
      theme: "traject-atql-light",
    });
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(
      screen.getByText("Read-only TrajectDB ATQL · Project scoped"),
    ).toBeVisible();
    // The same editor swaps models; it is not remounted.
    expect(editorState.instance).toBe(instance);
  });

  it("disposes both dialects' models when the page closes", async () => {
    const { unmount } = await renderPage();
    unmount();
    expect(editorState.disposed).toEqual([
      "sql-bench/project/sql",
      "sql-bench/project/atql",
    ]);
  });

  it("completes with the grammar of the dialect on screen", async () => {
    await renderPage();
    expect(editorState.selector).toEqual(["sql", "traject-atql"]);
    const suggest = () => {
      type("SELECT * FROM spans WHERE ");
      return editorState.provider.provideCompletionItems(editorState.model, {
        column: 27,
      }).suggestions;
    };
    expect(suggest().map((item) => item.label)).not.toContain("TRAJECTORY");
    choose("ATQL");
    const [first] = suggest();
    expect(first).toMatchObject({
      label: "TRAJECTORY",
      insertTextRules: 4,
      kind: 3,
      range: { startColumn: 27, endColumn: 27 },
    });
    expect(first).not.toHaveProperty("snippet");
  });

  it("sends the dialect with each run and marks the other dialect's result stale", async () => {
    sqlApi.run.mockImplementation(async ({ sql, dialect }) => ({
      id: dialect,
      state: "succeeded",
      sql,
      dialect,
      result: {
        columns: [{ name: "n", type: "UInt64" }],
        rows: [[1]],
        elapsed_ms: 1,
      },
    }));
    await renderPage();
    type("SELECT 1");
    click("Run query");
    await screen.findByRole("table");
    expect(sqlApi.run).toHaveBeenLastCalledWith(
      expect.objectContaining({ sql: "SELECT 1", dialect: "sql" }),
      expect.any(Object),
    );
    choose("ATQL");
    type("SELECT 1");
    expect(screen.getByLabelText(/Previous query results/)).toBeVisible();
    click("Run query");
    await waitFor(() =>
      expect(sqlApi.run).toHaveBeenLastCalledWith(
        expect.objectContaining({ sql: "SELECT 1", dialect: "atql" }),
        expect.any(Object),
      ),
    );
    await waitFor(() =>
      expect(screen.queryByLabelText(/Previous query results/)).toBeNull(),
    );
  });
});

describe("ATQL templates and syntax", () => {
  it("lists only the current dialect's examples, and undoes an inserted one", async () => {
    await renderPage();
    openLibrary("Examples");
    const names = () =>
      screen
        .getAllByRole("button", { name: /^Use example/ })
        .map((item) => item.getAttribute("aria-label"));
    expect(names()).toEqual(["Use example: Cost by model"]);
    type("SELECT 'my draft'");
    choose("ATQL");
    expect(names()).toHaveLength(7);
    expect(screen.queryByText("Cost by model")).toBeNull();
    type("SHOW TREE 'my draft'");
    click("Use example: Cluster recent failures");
    expect(editor()).toHaveValue("CLUSTER FAILURES K = 5");
    undo();
    expect(editor()).toHaveValue("SHOW TREE 'my draft'");
    choose("SQL");
    expect(editor()).toHaveValue("SELECT 'my draft'");
  });

  it("lists ATQL syntax in the catalog in ATQL mode and inserts it", async () => {
    await renderPage();
    expect(screen.queryByText("ATQL syntax")).toBeNull();
    choose("ATQL");
    fireEvent.click(screen.getByText("ATQL syntax"));
    fireEvent.click(
      screen.getByRole("button", { name: "Insert MATCHES", hidden: true }),
    );
    expect(editorState.instance.executeEdits).toHaveBeenCalledWith("catalog", [
      { range: "selection", text: "MATCHES 'timeout rate_limit'" },
    ]);
  });
});

describe("Saved and past queries by dialect", () => {
  it("opens a saved ATQL query in ATQL and leaves the SQL draft alone", async () => {
    const query = savedQuery({
      name: "Loops",
      dialect: "atql",
      sql: "SELECT trace_id FROM spans WHERE TRAJECTORY 'TOOL{>=3}'",
    });
    sqlApi.saved.mockResolvedValue({
      items: [query, savedQuery({ id: "old", name: "Count" })],
      has_more: false,
    });
    sqlApi.runSaved.mockResolvedValue({ id: "run", state: "succeeded" });
    await renderPage();
    type("SELECT 'draft'");
    openLibrary("Saved");
    const list = screen.getByRole("list", { name: "Saved queries" });
    const [loops, count] = within(list).getAllByRole("button");
    expect(within(loops).getByText("ATQL")).toBeVisible();
    expect(within(count).getByText("SQL")).toBeVisible();
    fireEvent.click(loops);
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(editor()).toHaveValue(query.sql);
    click("Run query");
    await waitFor(() =>
      expect(sqlApi.runSaved).toHaveBeenCalledWith(
        expect.objectContaining({ saved_query_id: "saved" }),
        expect.any(Object),
      ),
    );
    choose("SQL");
    expect(editor()).toHaveValue("SELECT 'draft'");
    expect(screen.getByText("Unsaved query")).toBeVisible();
  });

  it("restores the dialect of a shared query link", async () => {
    sqlApi.getSaved.mockResolvedValue(
      savedQuery({ dialect: "atql", sql: "CLUSTER FAILURES K = 3" }),
    );
    await renderPage("/observe/project/query?saved=saved");
    await waitFor(() => expect(editor()).toHaveValue("CLUSTER FAILURES K = 3"));
    expect(editor()).toHaveAccessibleName("ATQL query editor");
  });

  it("opens the trace tree of a Trace Detail link, and leaves running it to the reader", async () => {
    await renderPage(`/observe/project/query?dialect=atql&trace=${TRACE}`);
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(editor()).toHaveValue(`SHOW TREE '${TRACE}'`);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(sqlApi.run).not.toHaveBeenCalled();
    choose("SQL");
    expect(editor().value).toMatch(/^SELECT model/);
  });

  it.each([
    "x'; DROP TABLE spans; --",
    "SELECT * FROM spans",
    `${TRACE}' OR '1'='1`,
    "short",
  ])("never puts the text of a link into the editor: %s", async (trace) => {
    await renderPage(
      `/observe/project/query?dialect=atql&trace=${encodeURIComponent(trace)}`,
    );
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(editor()).toHaveValue(INITIAL_ATQL);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "This link has no valid trace ID.",
    );
  });

  it("reads no query from a link", async () => {
    await renderPage(
      "/observe/project/query?dialect=atql&sql=SELECT%201&query=SELECT%201",
    );
    expect(editor()).toHaveValue(INITIAL_ATQL);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("ignores a trace without the ATQL dialect", async () => {
    await renderPage(`/observe/project/query?trace=${TRACE}`);
    expect(editor()).toHaveAccessibleName("SQL query editor");
  });

  it("restores the dialect of a past run; older runs open as SQL", async () => {
    const created = { state: "succeeded", created_at: "2026-12-01T00:00:00Z" };
    sqlApi.history.mockResolvedValue({
      items: [
        { ...created, id: "a", sql: "SHOW TREE 'past'", dialect: "atql" },
        { ...created, id: "b", sql: "SELECT 2" },
      ],
    });
    await renderPage();
    click("History");
    let dialog = await screen.findByRole("dialog");
    const [atql, sql] = within(dialog).getAllByRole("button", {
      name: /Open in editor/,
    });
    expect(within(atql).getByText("ATQL")).toBeVisible();
    expect(within(sql).getByText("SQL")).toBeVisible();
    fireEvent.click(atql);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(editor()).toHaveValue("SHOW TREE 'past'");
    click("History");
    dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByText("SELECT 2"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(editor()).toHaveAccessibleName("SQL query editor");
    expect(editor()).toHaveValue("SELECT 2");
  });

  it("saves ATQL as a new query, never over the SQL query that is open", async () => {
    sqlApi.saved.mockResolvedValue({ items: [savedQuery()], has_more: false });
    sqlApi.save.mockImplementation(async (body) =>
      savedQuery({ ...body, id: "new" }),
    );
    await renderPage();
    openLibrary("Saved");
    fireEvent.click(screen.getByText("Saved query"));
    choose("ATQL");
    type("SHOW TREE 'x'");
    click("Save query");
    const dialog = screen.getByRole("dialog", { name: /^Save query/ });
    expect(within(dialog).getByText("ATQL")).toBeVisible();
    expect(
      within(dialog).getByText("Saves this ATQL · last 1 day"),
    ).toBeVisible();
    fireEvent.change(within(dialog).getByLabelText("Query name"), {
      target: { value: "Tree" },
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Save", exact: true }),
    );
    await waitFor(() =>
      expect(sqlApi.save).toHaveBeenCalledWith(
        expect.objectContaining({
          name: "Tree",
          sql: "SHOW TREE 'x'",
          dialect: "atql",
          chart: { type: "table" },
        }),
      ),
    );
    expect(sqlApi.update).not.toHaveBeenCalled();
  });

  it.each([
    ["CLUSTER FAILURES K = 5", false],
    ["SELECT count() FROM spans WHERE MATCHES 'timeout'", true],
  ])("offers %s to a dashboard: %s", async (sql, allowed) => {
    sqlApi.saved.mockResolvedValue({
      items: [savedQuery({ sql, dialect: "atql" })],
      has_more: false,
    });
    await renderPage();
    openLibrary("Saved");
    fireEvent.click(screen.getByText("Saved query"));
    const button = screen.getByRole("button", { name: "Add to dashboard" });
    const reason = screen.queryAllByText(/can’t go on a dashboard/);
    if (allowed) {
      expect(button).toBeEnabled();
      expect(reason).toHaveLength(0);
    } else {
      expect(button).toBeDisabled();
      expect(reason).toHaveLength(1);
      expect(button.parentElement).toHaveAttribute(
        "title",
        expect.stringMatching(/can’t go on a dashboard/),
      );
    }
  });
});

describe("Inspect Tree in ATQL", () => {
  it("runs SHOW TREE for the row's trace and shows the tree", async () => {
    sqlApi.run
      .mockResolvedValueOnce({
        id: "rows",
        state: "succeeded",
        dialect: "sql",
        sql: "SELECT trace_id FROM spans",
        result: {
          columns: [{ name: "trace_id", type: "String" }],
          rows: [[TRACE], ["not a trace id"]],
          elapsed_ms: 1,
        },
      })
      .mockResolvedValueOnce(treeJob);
    await renderPage();
    choose("ATQL");
    type("SELECT 'my ATQL draft'");
    choose("SQL");
    type("SELECT trace_id FROM spans");
    click("Run query");
    const inspect = await screen.findByRole("button", {
      name: /^Inspect Tree in ATQL/,
    });
    // The rows came from the last day, whatever the toolbar says by now.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Time window/ }));
    fireEvent.click(screen.getByRole("option", { name: "Last hour" }));
    await act(async () => fireEvent.click(inspect));
    expect(editor()).toHaveAccessibleName("ATQL query editor");
    expect(editor()).toHaveValue(`SHOW TREE '${TRACE}'`);
    const body = sqlApi.run.mock.calls.at(-1)[0];
    expect(body).toMatchObject({
      sql: `SHOW TREE '${TRACE}'`,
      dialect: "atql",
      project_id: "project",
    });
    expect(Date.parse(body.end) - Date.parse(body.start)).toBe(24 * 3600000);
    expect(
      await screen.findByRole("region", { name: "ATQL text result" }),
    ).toHaveTextContent("└─ llm.chat 640ms");
    expect(screen.queryByLabelText(/Previous query results/)).toBeNull();
    undo();
    expect(editor()).toHaveValue("SELECT trace_id FROM spans");
    choose("ATQL");
    expect(editor()).toHaveValue("SELECT 'my ATQL draft'");
  });
});

it("names TrajectDB, not the store it replaced, in every SQL Bench source", () => {
  const sources = import.meta.glob("./*.{js,jsx}", {
    query: "?raw",
    import: "default",
    eager: true,
  });
  // Split so that this file does not match itself.
  const replaced = new RegExp(["click", "house"].join(""), "i");
  expect(Object.keys(sources).length).toBeGreaterThan(20);
  expect(
    Object.entries(sources)
      .filter(([, source]) => replaced.test(source))
      .map(([path]) => path),
  ).toEqual([]);
});
