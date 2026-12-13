import React, { createRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { createTheme, ThemeProvider } from "@mui/material/styles";

import CustomJsonViewer from "../CustomJsonViewer";
import CustomJsonCellViewer from "src/sections/common/DevelopCellRenderer/CellRenderers/CustomJsonCellViewer";
import JsonCellEditor from "src/sections/develop-detail/DataTab/DoubleClickEditCell/JsonCellEditor";

// Renders the real @textea/json-viewer package through all three callers. A
// mock of the package would not notice an API or peer-dependency change in
// the pinned MUI 5 compatible release.
afterEach(cleanup);

const image =
  "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aPlsAAAAASUVORK5CYII=";
// Start of the SVG path of each json-viewer action icon.
const icons = {
  edit: "M3 17.25V21",
  save: "M9 16.17",
  add: "M19 3H5",
  remove: "M6 19c0",
  copy: "M16 1H4",
};
const row = (name) => screen.getByTestId(`data-key-pair${name}`);

function action(name, kind) {
  const target = row(name);
  fireEvent.mouseEnter(target);
  const icon = target.querySelector(`svg:has(path[d^="${icons[kind]}"])`);
  expect(icon).not.toBeNull();
  fireEvent.click(icon);
}

function renderThemed(child, mode = "light") {
  return render(
    <ThemeProvider theme={createTheme({ palette: { mode } })}>
      {child}
    </ThemeProvider>,
  );
}

function renderEditor(value) {
  const ref = createRef();
  const stopEditing = vi.fn();
  const onCellValueChanged = vi.fn();
  renderThemed(
    <JsonCellEditor
      ref={ref}
      value={value}
      api={{ stopEditing }}
      node={{ data: { id: "owned-row" } }}
      column={{}}
      colDef={{ field: "payload", cellEditorParams: { onCellValueChanged } }}
    />,
  );
  return {
    value: () => JSON.parse(ref.current.getValue()),
    stopEditing,
    onCellValueChanged,
  };
}

describe("JSON viewer callers with the real package", () => {
  it("searches nested keys and restores data with the debounced viewer", async () => {
    renderThemed(
      <CustomJsonViewer
        object={{ model: "gpt-4", metadata: { source: "api" } }}
        searchable
      />,
    );
    const input = screen.getByPlaceholderText("Search");
    expect(row("model").textContent).toContain("gpt-4");
    fireEvent.change(input, { target: { value: "source" } });
    await waitFor(() =>
      expect(screen.queryByTestId("data-key-pairmodel")).toBeNull(),
    );
    expect(row("metadata.source").textContent).toContain("api");
    fireEvent.change(input, { target: { value: "" } });
    await waitFor(() =>
      expect(screen.queryByTestId("data-key-pairmodel")).not.toBeNull(),
    );
  });

  it("renders markup-like JSON as text", () => {
    const { container } = renderThemed(
      <CustomJsonViewer object={{ text: "<img src=x onerror=alert(1)>" }} />,
    );
    expect(row("text").textContent).toContain("<img src=x");
    expect(container.querySelector("img")).toBeNull();
  });

  it("keeps the cell viewer read-only, hides copy and uses its image type", () => {
    const { container } = renderThemed(
      <CustomJsonCellViewer object={{ text: "cell value", picture: image }} />,
    );
    fireEvent.mouseEnter(row("text"));
    expect(
      container.querySelector(`svg:has(path[d^="${icons.copy}"])`),
    ).toBeNull();
    expect(
      container.querySelector(`svg:has(path[d^="${icons.edit}"])`),
    ).toBeNull();
    expect(screen.getByAltText("Base64 Preview").getAttribute("src")).toBe(
      image,
    );
  });

  it("keeps the expand click marker the parent grid reads", () => {
    renderThemed(
      <CustomJsonCellViewer object={{ nested: { leaf: "visible" } }} />,
    );
    const toggle = row("nested").querySelector(".data-key-toggle-expanded");
    expect(toggle).not.toBeNull();
    window.__jsonViewerClick = false;
    fireEvent.click(toggle);
    expect(window.__jsonViewerClick).toBe(true);
    expect(screen.queryByTestId("data-key-pairnested.leaf")).toBeNull();
    delete window.__jsonViewerClick;
  });

  it.each(["light", "dark"])(
    "uses the %s theme across all three callers",
    (mode) => {
      const { container } = renderThemed(
        <>
          <CustomJsonViewer object={{ text: "shared" }} />
          <CustomJsonCellViewer object={{ text: "cell" }} />
          <JsonCellEditor
            value='{"text":"editor"}'
            api={{ stopEditing() {} }}
          />
        </>,
        mode,
      );
      expect(
        container.querySelectorAll(`.json-viewer-theme-${mode}`).length,
      ).toBe(3);
    },
  );

  it.each([
    ['{"name":"Ada"}', { name: "Ada" }],
    ["[1,2]", [1, 2]],
    ["42", { root: 42 }],
    ['"hello"', { root: "hello" }],
    ["true", { root: true }],
    ["null", { root: null }],
    ["[]", { root: [] }],
    ["{}", { root: {} }],
  ])(
    "keeps the editor's initial and serialized value for %s",
    (input, expected) => {
      expect(renderEditor(input).value()).toEqual(expected);
    },
  );

  it("edits nested numbers and strings and keeps the apply callback", () => {
    const editor = renderEditor('{"name":"Ada","nested":{"count":1}}');
    action("name", "edit");
    fireEvent.change(
      row("name").querySelector("input,textarea:not([aria-hidden=true])"),
      { target: { value: "Grace" } },
    );
    action("name", "save");
    action("nested.count", "edit");
    fireEvent.change(
      row("nested.count").querySelector(
        "input,textarea:not([aria-hidden=true])",
      ),
      { target: { value: "7" } },
    );
    action("nested.count", "save");
    expect(editor.value()).toEqual({ name: "Grace", nested: { count: 7 } });
    fireEvent.click(screen.getByRole("button", { name: "Apply Changes" }));
    expect(editor.stopEditing).toHaveBeenCalledWith(true);
    expect(editor.onCellValueChanged).toHaveBeenCalledTimes(1);
    const event = editor.onCellValueChanged.mock.calls[0][0];
    expect(JSON.parse(event.newValue)).toEqual(editor.value());
    expect(event.type).toBe("cellValueChanged");
    expect(event.source).toBe("edit");
  });

  it("adds fields, refuses a duplicate key and deletes object and array entries", () => {
    const editor = renderEditor(
      '{"nested":{"count":1},"items":["first","second"]}',
    );
    action("nested", "add");
    fireEvent.change(screen.getByLabelText("Key"), {
      target: { value: "extra" },
    });
    fireEvent.change(screen.getByLabelText("Value"), {
      target: { value: '{"enabled":true}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add", exact: true }));
    expect(editor.value().nested.extra).toEqual({ enabled: true });
    action("nested", "add");
    fireEvent.change(screen.getByLabelText("Key"), {
      target: { value: "count" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add", exact: true }));
    expect(screen.queryByText("Key already exists")).not.toBeNull();
    fireEvent.click(
      screen.getByRole("button", { name: "Cancel", exact: true }),
    );
    action("nested.extra", "remove");
    action("items.0", "remove");
    expect(editor.value()).toEqual({ nested: { count: 1 }, items: ["second"] });
  });
});
