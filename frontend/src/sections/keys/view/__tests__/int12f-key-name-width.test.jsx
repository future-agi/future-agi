/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import SettingsKeysPage from "src/pages/dashboard/settings/api-keys/ApiKeysLandingPage";
import DevKeysView from "../dev-keys-view";

const state = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { get: state.get },
  endpoints: { keys: { getKeys: "/fixture/keys" } },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "fixture-user" } }),
}));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "fixture-user" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "fixture-org" }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "fixture-workspace" }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: ({ refreshGrid }) => (
    <button type="button" onClick={refreshGrid}>
      Refresh fixture list
    </button>
  ),
}));
vi.mock("src/pages/dashboard/settings/api-keys/CreateApiKey", () => ({
  default: ({ refreshGrid }) => (
    <button type="button" onClick={refreshGrid}>
      Refresh fixture list
    </button>
  ),
}));

// The grid libraries need browser layout. Record the width they are given
// and render the real name cells; emulate a fresh Settings server block on refresh.
vi.mock("ag-grid-react", () => ({
  AgGridReact: React.forwardRef(function SettingsGrid(
    { columnDefs, serverSideDatasource, onModelUpdated },
    ref,
  ) {
    const [rows, setRows] = React.useState([]);
    const [width, setWidth] = React.useState();
    const column = columnDefs.find(({ field }) => field === "key_name");
    const currentWidth = width ?? column.width ?? column.minWidth ?? 100;
    const requestRows = React.useCallback(() => {
      serverSideDatasource.getRows({
        request: { startRow: 0, endRow: 10 },
        success: ({ rowData }) => setRows(rowData),
        fail: vi.fn(),
      });
    }, [serverSideDatasource]);
    const api = React.useMemo(
      () => ({
        refreshServerSide: requestRows,
        forEachNode: (fn) => rows.forEach((data) => fn({ data })),
        getColumn: () => ({ getActualWidth: () => currentWidth }),
        setColumnWidths: ([{ newWidth }]) => setWidth(newWidth),
      }),
      [currentWidth, requestRows, rows],
    );
    React.useImperativeHandle(ref, () => ({ api }), [api]);
    React.useEffect(requestRows, [requestRows]);
    React.useLayoutEffect(() => {
      onModelUpdated?.({ api });
    }, [api, onModelUpdated]);
    const NameCell = column.cellRenderer;
    return (
      <div data-testid="key-name-column" data-width={currentWidth}>
        {rows.map((row) => (
          <NameCell
            key={row.id}
            data={row}
            value={row.key_name}
            column={{ colDef: column }}
          />
        ))}
      </div>
    );
  }),
}));

vi.mock("src/components/data-table", () => ({
  DataTable: ({ columns, data }) => {
    const {
      cell: NameCell,
      size,
      minSize,
    } = columns.find(({ id }) => id === "key_name");
    return (
      <div data-testid="key-name-column" data-width={size ?? minSize ?? 100}>
        {data.map((row) => (
          <NameCell
            key={row.id}
            row={{ original: row }}
            getValue={() => row.key_name}
          />
        ))}
      </div>
    );
  },
  DataTablePagination: () => null,
}));

const nameWidth = (name) =>
  [...name].reduce((width, char) => width + (char === "i" ? 3 : 11), 0);

beforeEach(() => {
  state.get.mockReset();
  vi.stubGlobal("matchMedia", (query) => ({
    matches: [...query.matchAll(/(min|max)-width:\s*([\d.]+)px/g)].every(
      ([, edge, value]) =>
        edge === "min" ? 1440 >= Number(value) : 1440 <= Number(value),
    ),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
  }));
  vi.stubGlobal("CanvasRenderingContext2D", class {});
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    measureText: (text) => ({ width: nameWidth(text) }),
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function mockRows(...names) {
  state.get.mockResolvedValue({
    data: {
      status: true,
      result: {
        table: names.map((key_name, index) => ({
          id: `fixture-${index}`,
          type: "user",
          key_name,
          enabled: true,
        })),
      },
    },
  });
}

function renderList(Page) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <Page />
    </QueryClientProvider>,
  );
}

it.each([
  ["Build", DevKeysView],
  ["Settings", SettingsKeysPage],
])(
  "sizes the %s desktop key name column from refreshed rows",
  async (_name, Page) => {
    // The two names have the same length but different glyph widths. The
    // widest name is not the first row, and an outlier cannot take over the table.
    const narrow = "i".repeat(25);
    const wide = "W".repeat(25);
    const outlier = "W".repeat(70);
    const width = () =>
      Number(screen.getByTestId("key-name-column").dataset.width);
    const refresh = (name) => {
      mockRows("Seed", name);
      fireEvent.click(
        screen.getByRole("button", { name: "Refresh fixture list" }),
      );
      return screen.findByText(name);
    };

    mockRows("Seed", narrow);
    renderList(Page);
    await screen.findByText(narrow);
    const start = width();

    await refresh(wide);
    const fitted = width();
    expect(fitted).toBeGreaterThan(start);
    expect(fitted).toBeGreaterThan(nameWidth(wide) + 20);

    await refresh(outlier);
    expect(width()).toBeGreaterThanOrEqual(fitted);
    expect(width()).toBeLessThanOrEqual(360);

    await refresh(narrow);
    expect(width()).toBe(start);
  },
);

it("shows the full Settings key name on hover when the desktop label is clipped", async () => {
  const name = "Fixture key with a very long name ".repeat(4).trim();
  mockRows(name);
  renderList(SettingsKeysPage);
  const label = await screen.findByText(name);
  Object.defineProperties(label, {
    scrollWidth: { value: 700 },
    clientWidth: { value: 300 },
  });
  fireEvent.mouseEnter(label);
  expect(await screen.findByRole("tooltip")).toHaveTextContent(name);
});
