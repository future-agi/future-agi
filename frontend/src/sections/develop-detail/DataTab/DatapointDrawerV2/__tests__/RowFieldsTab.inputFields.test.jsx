// The Input section lists one labelled field per column: the label, then the
// value, or a muted "Empty · Add value" link. Its count is the number of
// fields shown (no stray count for a folded empty strip).
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { palette } from "src/theme/palette";
import RowFieldsTab from "../RowFieldsTab";

vi.mock("src/sections/develop-detail/Review/correctionsGate", () => ({
  correctionsEnabled: () => true,
}));

vi.mock("../OutputCard", () => ({ default: () => null }));
vi.mock("../RowFieldsStrip", () => ({ default: () => null }));
vi.mock("../RowSectionBar", () => ({ default: () => null }));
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
  input: [field("c1", "question", "Why?"), field("c2", "context", "")],
  expected: [],
  outputs: [],
  evals: [],
  human: [],
  metadata: [],
  noRole: [],
  rowMetadata: { value: {} },
};
const mk = (start = () => {}) => ({
  canEdit: true,
  editingId: null,
  start,
  revert: () => {},
  apply: () => {},
  metaKey: "__row_metadata__",
});
const VIEW = { mode: "formatted", diffOn: false, asOf: null, collapseTick: 0 };
const row = { row_id: "R", c1: { cell_value: "Why?" }, c2: { cell_value: "" } };

const show = (model = MODEL, edit = mk()) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
        <RowFieldsTab model={model} row={row} view={VIEW} edit={edit} />
      </MemoryRouter>
    </QueryClientProvider>,
  );

afterEach(cleanup);

describe("Row detail Input fields", () => {
  it("shows an empty column as its own labelled field", () => {
    show();
    const empty = screen.getByTestId("field-card-context");
    expect(empty.textContent).toContain("context");
    expect(empty.textContent).toContain("Empty");
    expect(screen.queryByTestId("row-empty-fields")).toBeNull();
  });

  it("opens the editor from the Add value link of that field", () => {
    const start = vi.fn();
    show(MODEL, mk(start));
    fireEvent.click(
      screen.getByRole("button", { name: /Add a value to context/ }),
    );
    expect(start).toHaveBeenCalledWith("c2");
  });

  it.each(["light", "dark"])(
    "draws the Add value link in the link colour in %s mode",
    (mode) => {
      const theme = createTheme({ palette: palette(mode) });
      render(
        <ThemeProvider theme={theme}>
          <QueryClientProvider client={new QueryClient()}>
            <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
              <RowFieldsTab model={MODEL} row={row} view={VIEW} edit={mk()} />
            </MemoryRouter>
          </QueryClientProvider>
        </ThemeProvider>,
      );
      const link = screen.getByRole("button", {
        name: /Add a value to context/,
      });
      const probe = document.createElement("span");
      probe.style.color = theme.palette.text.link;
      expect(getComputedStyle(link).color).toBe(probe.style.color);
      expect(theme.palette.text.link).not.toBe(theme.palette.text.primary);
    },
  );

  it("counts the fields shown, one per column", () => {
    show();
    const section = screen.getByTestId("row-section-input");
    expect(section.textContent).toMatch(/Input\s*2/);
  });

  it("counts every column when all are empty", () => {
    const model = {
      ...MODEL,
      input: [field("c1", "question", ""), field("c2", "context", "")],
    };
    show(model);
    expect(screen.getByTestId("row-section-input").textContent).toMatch(
      /Input\s*2/,
    );
  });
});

// POST datasets/{id}/corrections/ is refused to a workspace Viewer (403 "Write
// access denied to this workspace"). A Member may suggest one, also on a
// dataset they may only view.
describe("Row detail Suggest correction by role", () => {
  const question = field("c1", "question", "Why?");
  const showAs = (role, canEdit) =>
    render(
      <AuthContext.Provider value={{ user: {}, authenticated: true, role }}>
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter initialEntries={["/dashboard/develop/ds-1?row=R"]}>
            <Routes>
              <Route
                path="/dashboard/develop/:dataset"
                element={
                  <RowFieldsTab
                    model={{
                      ...MODEL,
                      input: [
                        {
                          ...question,
                          column: { ...question.column, origin_type: "OTHERS" },
                        },
                      ],
                    }}
                    row={{
                      row_id: "R",
                      c1: { cell_value: "Why?", cell_id: "cell-1" },
                    }}
                    view={VIEW}
                    edit={{ ...mk(), canEdit }}
                  />
                }
              />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>
      </AuthContext.Provider>,
    );
  const suggest = () =>
    screen.queryByRole("button", { name: "Suggest correction" });

  it.each(["Viewer", "workspace_viewer"])("is not offered to a %s", (role) => {
    showAs(role, false);
    expect(screen.getByTestId("field-card-question")).toHaveTextContent("Why?");
    expect(suggest()).toBeNull();
  });

  it.each([
    ["Owner", true],
    ["Member", true],
    ["workspace_member", false],
  ])("is offered to a %s (may edit: %s)", (role, canEdit) => {
    showAs(role, canEdit);
    expect(suggest()).toBeEnabled();
  });
});

// The panel's Edit button and the key E can pick a field without a role.
describe("Row detail field being edited in a folded section", () => {
  const model = { ...MODEL, noRole: [field("n1", "notes", "free text")] };
  const noRole = () => screen.getByTestId("row-section-no-role");

  it("starts No role folded beside the other sections", () => {
    show(model);
    expect(within(noRole()).queryByText("free text")).toBeNull();
  });

  it("opens the section that holds the field", () => {
    show(model, { ...mk(), editingId: "n1" });
    expect(within(noRole()).getByDisplayValue("free text")).toBeInTheDocument();
  });

  it("leaves the section folded when another field is edited", () => {
    show(model, { ...mk(), editingId: "c1" });
    expect(within(noRole()).queryByTestId("field-card-notes")).toBeNull();
  });
});

describe("Row detail field cards, filled and empty alike", () => {
  const withRoles = {
    ...MODEL,
    input: [
      {
        ...field("c1", "question", "Why?"),
        column: {
          id: "c1",
          name: "question",
          data_type: "text",
          role: "input",
        },
      },
      {
        ...field("c2", "context", ""),
        column: { id: "c2", name: "context", data_type: "text", role: "input" },
      },
    ],
  };

  it("puts an empty field in the same card shell as a filled one", () => {
    show(withRoles);
    expect(screen.getByTestId("field-card-question")).toBeTruthy();
    expect(screen.getByTestId("field-card-context")).toBeTruthy();
    expect(screen.getByTestId("row-empty-field-c2")).toBeTruthy();
  });

  it("shows the role chip on the empty field too", () => {
    show(withRoles);
    expect(
      within(screen.getByTestId("field-card-context")).getByText("Input"),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("field-card-question")).getByText("Input"),
    ).toBeTruthy();
  });

  it("gives the empty field the same Edit action as a filled one", () => {
    show(withRoles);
    expect(
      within(screen.getByTestId("field-card-context")).getByRole("button", {
        name: "Edit context",
      }),
    ).toBeTruthy();
    expect(
      within(screen.getByTestId("field-card-question")).getByRole("button", {
        name: "Edit question",
      }),
    ).toBeTruthy();
  });

  it("does not offer a correction on an empty field", () => {
    show(withRoles);
    expect(
      within(screen.getByTestId("field-card-context")).queryByRole("button", {
        name: "Suggest correction",
      }),
    ).toBeNull();
  });
});
