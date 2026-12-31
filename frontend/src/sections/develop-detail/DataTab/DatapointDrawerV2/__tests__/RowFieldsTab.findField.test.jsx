// Find field and the panel's Edit together: the field that Edit opens is on
// screen, whatever was searched before or is typed during the edit.
import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import RowFieldsTab from "../RowFieldsTab";

vi.mock("../OutputCard", () => ({ default: () => null }));
vi.mock("../RowFieldsStrip", () => ({ default: ({ find }) => find }));
vi.mock("../MetadataSection", () => ({ default: () => null }));
vi.mock("../rowSummary", () => ({ rowSummaryParts: () => [] }));
vi.mock("src/sections/common/Collab/FieldCollabMenu", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Collab/FieldTranslation", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useGetDatasetDetail: () => ({ data: undefined }),
}));
vi.mock("src/sections/common/ux/oneview/useOutline", () => ({
  default: () => ({
    isOpen: () => true,
    toggle: () => {},
    allOpen: true,
    collapseAll: () => {},
    expandAll: () => {},
  }),
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => true,
}));

const field = (id, name, value) => ({
  column: { id, name, data_type: "text" },
  value,
});
const MODEL = {
  input: [field("c1", "question", "Why?")],
  expected: [],
  outputs: [],
  evals: [],
  human: [],
  metadata: [],
  noRole: [field("n1", "notes", "free text")],
  rowMetadata: { value: {} },
};
const VIEW = { mode: "formatted", diffOn: false, asOf: null, collapseTick: 0 };

const ui = (editingId, model = MODEL) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
      <RowFieldsTab
        model={model}
        row={{ row_id: "R" }}
        view={VIEW}
        edit={{
          canEdit: true,
          editingId,
          start: () => {},
          revert: () => {},
          apply: () => {},
          metaKey: "__row_metadata__",
        }}
      />
    </MemoryRouter>
  </QueryClientProvider>
);
const find = () => screen.getByRole("textbox", { name: "Find field" });
const search = (text) => fireEvent.change(find(), { target: { value: text } });

/** A panel wide enough for Input and Expected side by side. */
const widePanel = () =>
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(onResize) {
        this.onResize = onResize;
      }
      observe() {
        this.onResize([{ contentRect: { width: 1200 } }]);
      }
      unobserve() {}
      disconnect() {}
    },
  );

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Row panel: Find field and Edit", () => {
  it.each([
    ["question", "notes", "n1", "free text"],
    ["notes", "question", "c1", "Why?"],
  ])(
    "a search for %s ends when Edit opens %s",
    (text, name, editingId, value) => {
      const { rerender } = render(ui(null));
      search(text);
      expect(screen.queryByTestId(`field-card-${name}`)).toBeNull();

      rerender(ui(editingId));
      expect(screen.getByDisplayValue(value)).toBeInTheDocument();
      expect(find()).toHaveValue("");
    },
  );

  it("keeps a search that finds the field", () => {
    const { rerender } = render(ui(null));
    search("note");
    rerender(ui("n1"));
    expect(screen.getByDisplayValue("free text")).toBeInTheDocument();
    expect(find()).toHaveValue("note");
  });

  it("keeps the draft when a search is typed during the edit", () => {
    render(ui("n1"));
    fireEvent.change(screen.getByDisplayValue("free text"), {
      target: { value: "half a sentence" },
    });
    search("question");
    expect(screen.getByDisplayValue("half a sentence")).toBeInTheDocument();
    expect(screen.getByTestId("field-card-question")).toBeInTheDocument();
  });

  it("keeps the draft when the search hides the field before it", () => {
    const noRole = [field("n0", "source", "web"), ...MODEL.noRole];
    render(ui("n1", { ...MODEL, noRole }));
    fireEvent.change(screen.getByDisplayValue("free text"), {
      target: { value: "half a sentence" },
    });
    search("notes");
    expect(screen.queryByTestId("field-card-source")).toBeNull();
    expect(screen.getByDisplayValue("half a sentence")).toBeInTheDocument();
  });

  it("keeps the draft when the search hides the other side", () => {
    widePanel();
    const expected = [field("e1", "answer", "Because")];
    render(ui("e1", { ...MODEL, expected }));
    fireEvent.change(screen.getByDisplayValue("Because"), {
      target: { value: "half a sentence" },
    });
    search("answer");
    expect(screen.queryByTestId("row-section-input")).toBeNull();
    expect(screen.getByDisplayValue("half a sentence")).toBeInTheDocument();
  });
});
