// Row layouts against the real backend: the Row tab creates, changes, copies
// and deletes them through /model-hub/r3/saved-views/. The answers below have
// the shape of futureagi/model_hub/views/dataset_views.py, and the fake server
// refuses what its serializers refuse.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import {
  datasetCaps,
  setRealBackendForTests,
} from "src/sections/develop/realBackendCaps";
import { useLayoutStore } from "src/sections/common/ux/oneview/layoutPrefs";
import {
  toOperations,
  useChangeSetStore,
} from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import { writeCellClassic } from "src/sections/develop-detail/DataTab/Versions/classicWrites";
import { onCellValueChangedWrapper } from "src/sections/develop-detail/DataTab/common";
import { availableControlKinds } from "../changeSetKinds";
import RowLayoutTab from "../RowLayoutTab";

const http = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, ...http } };
});
vi.mock("@monaco-editor/react", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: vi.fn(),
  default: vi.fn(),
}));
const { notify } = await import("src/sections/common/ux/toast");

const DATASET = "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11";
const TARGET = "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c12";
const ROW = "6d1b1f7e-3c55-4a2b-8e4b-1f6a9c2d7e01";
const VIEWS = "/model-hub/r3/saved-views/";
const ME = { id: "user-me", name: "Mina" };
const idOf = (n) => `9a4c5f10-0000-4000-8000-00000000000${n}`;

const COLUMNS = {
  message: { id: "c1", name: "message", role: "input", origin_type: "OTHERS" },
  reply: { id: "c2", name: "reply", role: "expected", origin_type: "OTHERS" },
  topic: { id: "c3", name: "topic", origin_type: "classification" },
};
const field = (column, value) => ({
  column: { data_type: "text", ...column },
  value,
  original: value,
  edited: false,
});
const MODEL = {
  input: [field(COLUMNS.message, "Where is my refund?")],
  expected: [field(COLUMNS.reply, "It takes 5 days.")],
  metadata: [],
  noRole: [],
  outputs: [
    {
      column: { data_type: "text", ...COLUMNS.topic },
      cell: { cell_value: "refund" },
      evals: [],
    },
  ],
  evals: [],
  human: [],
};
const FIELDS = [
  { column_id: "c1", column_name: "message", side: "left" },
  { column_id: "c2", column_name: "reply", side: "right" },
  { column_id: "c3", column_name: "topic", side: "right" },
].map((f) => ({ ...f, view: "auto", hidden: false }));
const LAYOUT = {
  v: 1,
  row_kind: "row",
  columns: 1,
  fields: FIELDS,
  controls: [],
};

// ---------------------------------------------------------- the fake server
let stored;
let pageSize;

const saved = (n, over = {}) => ({
  id: idOf(n),
  surface: "rowLayout",
  scope: DATASET,
  name: `Layout ${n}`,
  state: { layout: LAYOUT },
  shared: true,
  mine: false,
  can_delete: false,
  created_by: "Asha",
  created_at: "2026-12-24T00:00:00Z",
  ...over,
});
const answer = (result) => ({ data: { status: true, result } });
// The axios wrapper rejects with the answer's own body.
const refuse = (statusCode, message) =>
  Promise.reject({ status: false, message, result: message, statusCode });

const keysAre = (body, keys) =>
  JSON.stringify(Object.keys(body).sort()) === JSON.stringify([...keys].sort());

function serve() {
  http.get.mockImplementation(async (url, { params } = {}) => {
    if (url === VIEWS) {
      const all = stored.filter(
        (v) => v.surface === params.surface && v.scope === params.scope,
      );
      const from = params.after
        ? all.findIndex((v) => v.id === params.after) + 1
        : 0;
      const page = all.slice(from, from + pageSize);
      return answer({
        results: page,
        next: from + pageSize < all.length ? page.at(-1).id : null,
      });
    }
    if (url === "/model-hub/develops/get-datasets-names/")
      return answer({
        datasets: [
          { dataset_id: DATASET, name: "Tickets" },
          { dataset_id: TARGET, name: "Archive" },
        ],
      });
    if (url === `/model-hub/develops/${TARGET}/get-dataset-table/`)
      return answer({
        column_config: [
          { ...COLUMNS.message, id: "t1" },
          { ...COLUMNS.topic, id: "t3" },
        ],
      });
    throw new Error(`Unexpected read ${url}`);
  });
  http.post.mockImplementation(async (url, body) => {
    const { shared = false, ...rest } = body;
    if (url !== VIEWS || !keysAre(rest, ["surface", "scope", "name", "state"]))
      return refuse(400, "Unknown field.");
    const view = saved(stored.length + 1, {
      ...rest,
      shared,
      mine: true,
      can_delete: true,
      created_by: ME.name,
    });
    stored = [...stored, view];
    return answer(view);
  });
  http.put.mockImplementation(async (url, body) => {
    const view = stored.find((v) => url === `${VIEWS}${v.id}/`);
    if (!view) return refuse(404, "Not found.");
    if (
      !keysAre(body, ["surface", "name", "state", "shared"]) ||
      !keysAre(body.state, ["layout"])
    )
      return refuse(400, "Unknown field.");
    const next = { ...view, ...body };
    stored = stored.map((v) => (v === view ? next : v));
    return answer(next);
  });
  http.delete.mockImplementation(async (url) => {
    const view = stored.find((v) => url === `${VIEWS}${v.id}/`);
    if (!view) return refuse(404, "Not found.");
    stored = stored.filter((v) => v !== view);
    return answer({ id: view.id });
  });
}

// ---------------------------------------------------------------- the page
const page = (props = {}) => (
  <AuthContext.Provider value={{ user: ME }}>
    <RowLayoutTab
      datasetId={DATASET}
      rowId={ROW}
      row={{ row_id: ROW, order: 3 }}
      model={MODEL}
      edit={{ canEdit: true, editingId: null }}
      viewer={false}
      asOfVersion={null}
      {...props}
    >
      <div>Default row fields</div>
    </RowLayoutTab>
  </AuthContext.Provider>
);

const openMenu = () => {
  fireEvent.click(screen.getByTestId("row-layout-button"));
  return screen.getByRole("menu");
};
const choose = async (name) => {
  openMenu();
  fireEvent.click(await screen.findByTestId(`layout-option-${name}`));
  await waitFor(() =>
    expect(screen.getByTestId("row-layout-button")).toHaveTextContent(name),
  );
};
const customize = () => {
  openMenu();
  fireEvent.click(screen.getByTestId("layout-customize"));
};
const nameIt = (value) =>
  fireEvent.change(screen.getByTestId("layout-name"), { target: { value } });
const loaded = () => waitFor(() => expect(http.get).toHaveBeenCalled());
/** RowView's `edit` while the editor of one column is open. */
const editing = (editingId) => ({
  canEdit: true,
  editingId,
  applyRef: { current: null },
  start: vi.fn(),
  cancel: vi.fn(),
  apply: vi.fn(),
  revert: vi.fn(),
});

beforeEach(() => {
  stored = [];
  pageSize = 100;
  window.localStorage.clear();
  useLayoutStore.setState({ byKey: {} });
  useChangeSetStore.setState({ sets: {} });
  Object.values(http).forEach((fn) => fn.mockReset());
  notify.mockClear();
  serve();
  setRealBackendForTests(true);
});
afterEach(() => setRealBackendForTests(null));

describe("row layouts on the real backend", () => {
  it("creates a layout, changes it in place and deletes it", async () => {
    render(page());
    expect(screen.getByText("Default row fields")).toBeInTheDocument();
    await loaded();
    expect(http.get).toHaveBeenCalledWith(VIEWS, {
      params: { surface: "rowLayout", scope: DATASET },
    });

    customize();
    nameIt("Refund review");
    fireEvent.click(screen.getByTestId("layout-save"));
    await waitFor(() =>
      expect(screen.getByTestId("row-layout-button")).toHaveTextContent(
        "Refund review",
      ),
    );
    expect(http.post).toHaveBeenCalledWith(VIEWS, {
      surface: "rowLayout",
      scope: DATASET,
      name: "Refund review",
      state: { layout: LAYOUT },
      shared: true,
    });
    expect(screen.queryByText("Default row fields")).toBeNull();
    expect(screen.getByTestId("layout-field-message")).toBeInTheDocument();

    customize();
    expect(screen.getByTestId("layout-save")).toHaveTextContent("Save changes");
    fireEvent.click(screen.getByLabelText("Hide reply"));
    fireEvent.click(screen.getByLabelText("Just for me"));
    fireEvent.click(screen.getByTestId("layout-save"));
    await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
    expect(http.put).toHaveBeenCalledWith(`${VIEWS}${idOf(1)}/`, {
      surface: "rowLayout",
      name: "Refund review",
      state: {
        layout: {
          ...LAYOUT,
          fields: FIELDS.map((f) => ({ ...f, hidden: f.column_id === "c2" })),
        },
      },
      shared: false,
    });
    await screen.findByTestId("layout-hidden-toggle");
    expect(screen.queryByTestId("layout-field-reply")).toBeNull();
    expect(http.post).toHaveBeenCalledTimes(1);

    await waitFor(() =>
      expect(screen.queryByTestId("layout-panel")).toBeNull(),
    );
    openMenu();
    fireEvent.click(screen.getByTestId("layout-delete"));
    fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
    await waitFor(() =>
      expect(http.delete).toHaveBeenCalledWith(`${VIEWS}${idOf(1)}/`),
    );
    expect(await screen.findByText("Default row fields")).toBeInTheDocument();
    expect(stored).toEqual([]);
  });

  it("lets a viewer keep private layouts and only use shared ones", async () => {
    stored = [saved(1)];
    render(page({ viewer: true, edit: { canEdit: false } }));
    await loaded();
    await choose("Layout 1");
    openMenu();
    expect(screen.queryByTestId("layout-delete")).toBeNull();
    fireEvent.click(screen.getByTestId("layout-customize"));
    expect(
      screen.getByLabelText("For everyone on this dataset"),
    ).toBeDisabled();
    // Someone else's layout is never changed in place.
    expect(screen.getByTestId("layout-save")).toHaveTextContent("Save layout");
    nameIt("Mine");
    fireEvent.click(screen.getByTestId("layout-save"));
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(http.post.mock.calls[0][1]).not.toHaveProperty("shared");
    expect(http.put).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByTestId("row-layout-button")).toHaveTextContent("Mine"),
    );
  });

  it("does not offer to change or delete a shared layout the role may not", async () => {
    // Shared by this person before their role was lowered.
    stored = [saved(1, { mine: true, created_by: ME.name })];
    render(page({ viewer: true, edit: { canEdit: false } }));
    await loaded();
    await choose("Layout 1");
    openMenu();
    expect(screen.queryByTestId("layout-delete")).toBeNull();
    fireEvent.click(screen.getByTestId("layout-customize"));
    nameIt("Layout 1");
    expect(screen.getByTestId("layout-save")).toHaveTextContent("Save layout");
  });

  it("reads every page and never a grid view", async () => {
    pageSize = 2;
    stored = [
      ...[1, 2, 3, 4, 5].map((n) => saved(n)),
      saved(6, { surface: "grid", name: "Grid view" }),
    ];
    render(page());
    openMenu();
    expect(await screen.findByTestId("layout-option-Layout 5")).toBeVisible();
    expect(screen.queryByText("Grid view")).toBeNull();
    const reads = http.get.mock.calls.filter(([url]) => url === VIEWS);
    expect(reads.map(([, { params }]) => params.after)).toEqual([
      undefined,
      idOf(2),
      idOf(4),
    ]);
  });

  it("shows a hidden field while it is edited, and where the scores are", async () => {
    const fields = FIELDS.map((f) => ({ ...f, hidden: f.column_id === "c2" }));
    stored = [saved(1, { state: { layout: { ...LAYOUT, fields } } })];
    const { rerender } = render(page());
    await loaded();
    await choose("Layout 1");
    expect(screen.queryByTestId("layout-field-reply")).toBeNull();
    expect(screen.queryByTestId("layout-results-note")).toBeNull();

    const outputs = [
      { ...MODEL.outputs[0], evals: [{ column: { id: "e1" } }] },
    ];
    rerender(page({ edit: editing("c2"), model: { ...MODEL, outputs } }));
    expect(screen.getByTestId("layout-field-reply")).toBeInTheDocument();
    expect(screen.getByTestId("layout-results-note")).toHaveTextContent(
      "Default layout",
    );
  });

  it("opens the editor of a field that its renderer draws", async () => {
    const custom = FIELDS.map((f) =>
      f.column_id === "c2" ? { ...f, view: "custom" } : f,
    );
    const layout = {
      ...LAYOUT,
      columns: 2,
      fields: custom,
      renderer: { html: "<p>mine</p>", height: 240, sha256: "digest-1" },
    };
    stored = [saved(1, { mine: true, state: { layout } })];
    const { rerender } = render(page());
    await loaded();
    await choose("Layout 1");
    const frame = screen.getByTestId("layout-renderer-frame");
    expect(screen.queryByTestId("layout-field-reply")).toBeNull();

    rerender(page({ edit: editing("c2") }));
    const card = screen.getByTestId("layout-field-reply");
    expect(
      within(card).getByDisplayValue("It takes 5 days."),
    ).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: /Apply/ })).toBeEnabled();
    // The same frame: opening the editor does not run the code again.
    expect(screen.getByTestId("layout-renderer-frame")).toBe(frame);

    rerender(page());
    expect(screen.queryByTestId("layout-field-reply")).toBeNull();
    expect(screen.getByTestId("layout-renderer-frame")).toBe(frame);
  });

  it("says that a refused save did not happen and keeps the draft", async () => {
    http.post.mockImplementation(() =>
      refuse(409, "A layout with that name already exists."),
    );
    render(page());
    await loaded();
    customize();
    nameIt("Refund review");
    fireEvent.click(screen.getByTestId("layout-save"));
    await waitFor(() => expect(notify).toHaveBeenCalledTimes(1));
    expect(notify).toHaveBeenCalledWith(
      "A layout with that name already exists.",
      expect.objectContaining({ variant: "error" }),
    );
    expect(screen.getByTestId("layout-name")).toHaveValue("Refund review");
    expect(screen.getByTestId("row-layout-button")).toHaveTextContent(
      "Default",
    );
  });

  it("says that the layouts did not load, and reads them again", async () => {
    http.get.mockImplementationOnce(() => refuse(500, "Server error"));
    // The first read of the tab is the layout list.
    stored = [saved(1)];
    render(page());
    const alert = await screen.findByTestId("row-layout-load-error");
    expect(screen.getByText("Default row fields")).toBeInTheDocument();
    fireEvent.click(within(alert).getByText("Retry"));
    await waitFor(() =>
      expect(screen.queryByTestId("row-layout-load-error")).toBeNull(),
    );
    await choose("Layout 1");
  });
});

describe("a shared layout's own code", () => {
  const coded = (html, sha256) =>
    saved(1, {
      state: { layout: { ...LAYOUT, renderer: { html, height: 240, sha256 } } },
    });

  it("asks before it runs, and again when its author changed it", async () => {
    stored = [coded("<p>first</p>", "digest-1")];
    const first = render(page());
    await loaded();
    await choose("Layout 1");
    expect(screen.queryByTestId("layout-renderer-frame")).toBeNull();
    fireEvent.click(screen.getByTestId("layout-renderer-run"));
    expect(screen.getByTestId("layout-renderer-frame")).toBeInTheDocument();
    first.unmount();

    const again = render(page());
    expect(
      await screen.findByTestId("layout-renderer-frame"),
    ).toBeInTheDocument();
    again.unmount();

    stored = [coded("<p>second</p>", "digest-2")];
    render(page());
    expect(
      await screen.findByTestId("layout-renderer-consent"),
    ).toHaveTextContent("code written by Asha");
    expect(screen.queryByTestId("layout-renderer-frame")).toBeNull();
  });

  it.each([
    ["changed it", () => [coded("<p>second</p>", "digest-2")]],
    ["took it away", () => []],
  ])("still asks in Customize after its author %s", async (_, later) => {
    stored = [coded("<p>first</p>", "digest-1")];
    const queryClient = new QueryClient();
    render(page(), { queryClient });
    await loaded();
    await choose("Layout 1");
    customize();
    expect(screen.getByTestId("layout-renderer-consent")).toBeInTheDocument();

    // The list is read again, as when the tab gets focus back.
    stored = later();
    await act(() => queryClient.invalidateQueries());
    expect(screen.getByTestId("layout-renderer-consent")).toHaveTextContent(
      "code written by Asha",
    );
    expect(screen.queryByTestId("layout-renderer-frame")).toBeNull();
    fireEvent.click(screen.getByTestId("layout-renderer-run"));
    expect(screen.getByTestId("layout-renderer-frame")).toBeInTheDocument();

    nameIt("Mine");
    fireEvent.click(screen.getByTestId("layout-save"));
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    // The copy still says who wrote the code.
    expect(http.post.mock.calls[0][1].state.layout.renderer).toMatchObject({
      html: "<p>first</p>",
      author: "Asha",
    });
  });
});

describe("a layout's buttons on the real backend", () => {
  const button = {
    id: "ctl_1",
    label: "Use the policy",
    kind: "set_field",
    column_id: "c2",
    value: "Refunds take 5 days.",
  };
  const tag = { id: "ctl_2", label: "Tag it", kind: "add_tag", tag: "x" };
  const archive = {
    id: "ctl_3",
    label: "Archive it",
    kind: "set_status",
    status: "archived",
    reason: "Duplicate",
  };
  const withButtons = () =>
    saved(1, {
      state: { layout: { ...LAYOUT, controls: [button, tag, archive] } },
    });
  const pendingOps = () => useChangeSetStore.getState().getOps(DATASET);
  const press = (label) =>
    fireEvent.click(screen.getByTestId(`layout-btn-${label}`));

  it("adds pending changes that Save version can store", async () => {
    stored = [withButtons()];
    render(page());
    await loaded();
    await choose("Layout 1");
    ["Use the policy", "Tag it", "Archive it"].forEach(press);
    // dataset_version_save.py refuses the whole save over any other field.
    expect(toOperations(pendingOps())).toEqual([
      {
        op: "update_cell",
        row_id: ROW,
        column_id: "c2",
        value: "Refunds take 5 days.",
        source: { kind: "layout", layout_id: idOf(1), name: "Layout 1" },
      },
      { op: "set_tags", row_ids: [ROW], add: ["x"], remove: [] },
      {
        op: "set_status",
        row_ids: [ROW],
        status: "archived",
        reason: "Duplicate",
      },
    ]);
  });

  it("gives way to a value stored in the same cell after it", async () => {
    stored = [withButtons()];
    render(page());
    await loaded();
    await choose("Layout 1");
    const typed = { datasetId: DATASET, rowId: ROW, columnId: "c2" };
    const inRowView = () => writeCellClassic({ ...typed, value: "Typed" });

    press("Use the policy");
    press("Tag it");
    http.post.mockImplementationOnce(() => refuse(400, "Not a value."));
    await expect(inRowView()).rejects.toMatchObject({ statusCode: 400 });
    expect(pendingOps().map((o) => o.op)).toEqual(["update_cell", "set_tags"]);
    http.post.mockImplementationOnce(async () => answer("Updated"));
    await act(inRowView);
    // Save version would have put the button's value back over it.
    expect(pendingOps().map((o) => o.op)).toEqual(["set_tags"]);

    // A press while the write is on its way is the newer change.
    press("Use the policy");
    let finish;
    http.post.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          finish = resolve;
        }),
    );
    const writing = inRowView();
    press("Use the policy");
    finish(answer("Updated"));
    await writing;
    expect(pendingOps().map((o) => o.op)).toEqual(["set_tags", "update_cell"]);

    // The grid writes its cells itself.
    http.post.mockImplementationOnce(async () => answer("Updated"));
    act(() =>
      onCellValueChangedWrapper(
        new QueryClient(),
        DATASET,
      )({
        type: "cellValueChanged",
        source: "edit",
        newValue: "Typed",
        oldValue: "It takes 5 days.",
        data: { row_id: ROW },
        column: { colId: "c2", colDef: { dataType: "text" } },
        api: { getRowNode: () => ({ data: { row_id: ROW } }) },
      }),
    );
    await waitFor(() =>
      expect(pendingOps().map((o) => o.op)).toEqual(["set_tags"]),
    );
  });

  it("offers status and tags where the grid offers them", async () => {
    const caps = (over) => ({
      pendingChanges: true,
      selectionStatusTags: true,
      ...over,
    });
    expect(availableControlKinds(undefined, caps())).toEqual([
      "set_field",
      "set_status",
      "add_tag",
    ]);
    expect(
      availableControlKinds(undefined, caps({ selectionStatusTags: false })),
    ).toEqual(["set_field"]);
    // Without versions no change of a button could be saved.
    expect(
      availableControlKinds(undefined, caps({ pendingChanges: false })),
    ).toEqual([]);

    stored = [withButtons()];
    render(page());
    await loaded();
    await choose("Layout 1");
    expect(screen.queryByTestId("layout-btn-Tag it") !== null).toBe(
      datasetCaps().selectionStatusTags,
    );
  });

  it("is off where the person may not change the row", async () => {
    stored = [withButtons()];
    render(page({ edit: { canEdit: false } }));
    await loaded();
    await choose("Layout 1");
    expect(screen.getByTestId("layout-btn-Use the policy")).toBeDisabled();
    expect(screen.getByTestId("layout-buttons-reason")).toHaveTextContent(
      "You can't change this row",
    );
  });
});

describe("copying a layout", () => {
  it("matches every column of the other dataset and saves it there", async () => {
    stored = [saved(1)];
    render(page());
    await loaded();
    await choose("Layout 1");
    openMenu();
    fireEvent.click(screen.getByTestId("layout-copy"));
    const target = await screen.findByTestId("copy-layout-target");
    fireEvent.mouseDown(target);
    fireEvent.click(await screen.findByRole("option", { name: "Archive" }));
    expect(await screen.findByTestId("copy-layout-preview")).toHaveTextContent(
      "2 of 3 fields matched by name. Not in Archive: reply (left out of the copy).",
    );
    fireEvent.click(screen.getByTestId("copy-layout-submit"));
    await screen.findByTestId("copy-layout-result");
    expect(http.post).toHaveBeenCalledWith(VIEWS, {
      surface: "rowLayout",
      scope: TARGET,
      name: "Layout 1",
      state: {
        layout: {
          ...LAYOUT,
          fields: [
            { ...FIELDS[0], column_id: "t1" },
            { ...FIELDS[2], column_id: "t3" },
          ],
        },
      },
      shared: true,
    });
  });
});
