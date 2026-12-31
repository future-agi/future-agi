// @vitest-environment jsdom
// A refused datasets list always has a way out. A `?group=` the server can't
// group by is never sent, and the refusal screen offers only buttons that
// change the next request, plus Try again.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { setRealBackendForTests } from "../realBackendCaps";
import { queryableGroup } from "../organize/datasetListView";
import DevelopView from "../DevelopView";

const h = vi.hoisted(() => ({
  noop: () => {},
  Null: () => null,
  get: vi.fn(),
  refuse: null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: h.noop,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.Null,
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", async (importOriginal) => ({
  ...(await importOriginal()),
  ViewMenu: h.Null,
}));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
// The grid itself is not under test: like the real one, it shows the page's
// empty content when it has no rows.
/* eslint-disable react/prop-types */
vi.mock("src/components/data-table", async (importOriginal) => ({
  ...(await importOriginal()),
  DataTable: ({ data, emptyContent }) => (
    <div data-testid="list-empty">
      {data.length
        ? data.map((row) => <div key={row.id}>{row.name}</div>)
        : emptyContent}
    </div>
  ),
  DataTablePagination: h.Null,
}));
/* eslint-enable react/prop-types */

const QUERY = "/model-hub/datasets/query/";
const SENTENCE = "This list can't be read that way.";
const listReads = () =>
  h.get.mock.calls.filter(([url]) => url === QUERY).map(([, c]) => c.params);
const button = (name) =>
  within(screen.getByTestId("list-empty")).queryByRole("button", { name });

let client;
const mount = (query = "") =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { route: `/dashboard/develop${query}` },
  );

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.refuse = () => false;
  h.get.mockReset().mockImplementation(async (url, config) => {
    if (url === "/api/capabilities/")
      return { data: { features: { dataset_stars: { allowed: true } } } };
    if (url !== QUERY) return { data: { status: true, result: {} } };
    if (h.refuse(config.params))
      throw Object.assign(new Error(SENTENCE), {
        status: false,
        result: SENTENCE,
        statusCode: 400,
      });
    return {
      data: {
        status: true,
        result: {
          datasets: [{ id: "d1", name: "Tickets", tags: [] }],
          total_pages: 1,
          total_count: 1,
          groups: null,
          folders: [],
          facets: {},
          metadata_types: {},
          left_out: {},
        },
      },
    };
  });
  setRealBackendForTests(true);
  setLaunchOverrideForTest({ launch: true });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

describe("?group= in the datasets list", () => {
  it.each([
    ["owner", "owner"],
    ["metadata.tier", "metadata.tier"],
    // A field, but not one to group by.
    ["name", ""],
    ["nonsense", ""],
    ["metadata.", ""],
    ["", ""],
    [undefined, ""],
  ])("%s is asked for as %j", (group, asked) => {
    expect(queryableGroup(group)).toBe(asked);
  });

  it("shows the list for a link with an unknown group", async () => {
    h.refuse = (params) => "group_by" in params;
    mount("?group=nonsense");
    expect(await screen.findByText("Tickets")).toBeVisible();
    expect(listReads().every((params) => !("group_by" in params))).toBe(true);
  });

  it("still sends a group the server knows", async () => {
    mount("?group=owner");
    await screen.findByText("Tickets");
    expect(listReads()[0].group_by).toBe("owner");
  });
});

describe("a refused datasets list", () => {
  it("resets a refused group: Clear filters would do nothing", async () => {
    // Its shape is right, but no dataset has the key.
    h.refuse = (params) => "group_by" in params;
    mount("?group=metadata.gone");
    expect(
      await screen.findByText("This view can't be answered"),
    ).toBeVisible();
    expect(button("Clear filters")).toBeNull();
    fireEvent.click(button("Reset view"));
    expect(await screen.findByText("Tickets")).toBeVisible();
  });

  it("clears a refused filter, or resets the whole view", async () => {
    h.refuse = (params) => "filters" in params;
    const f = encodeURIComponent(
      JSON.stringify([
        {
          column_id: "tag",
          filter_config: {
            filter_type: "categorical",
            filter_op: "in",
            filter_value: ["billing"],
          },
        },
      ]),
    );
    mount(`?f=${f}`);
    expect(
      await screen.findByText("This filter can't be answered"),
    ).toBeVisible();
    expect(button("Reset view")).toBeVisible();
    fireEvent.click(button("Clear filters"));
    expect(await screen.findByText("Tickets")).toBeVisible();
  });

  it("with nothing to clear, offers only Try again, and it reads again", async () => {
    h.refuse = () => true;
    mount();
    expect(
      await screen.findByText("This view can't be answered"),
    ).toBeVisible();
    expect(button("Clear filters")).toBeNull();
    expect(button("Reset view")).toBeNull();
    h.refuse = () => false;
    fireEvent.click(button("Try again"));
    await waitFor(() => expect(screen.getByText("Tickets")).toBeVisible());
  });
});
