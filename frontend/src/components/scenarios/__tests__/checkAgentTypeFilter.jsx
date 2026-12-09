import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, expect, vi } from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axios from "src/utils/axios";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Viewer" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("src/components/data-table", async () => ({
  DataTable: ({ data, isLoading, emptyMessage }) =>
    !isLoading && !data.length ? emptyMessage : null,
  DataTablePagination: (
    await import("src/components/data-table/DataTablePagination")
  ).default,
}));

// Requests go through the real axios client, whose contract check would
// otherwise load the contract on the first request and delay it.
beforeAll(() => loadOpenApiContract());

const originalAdapter = axios.defaults.adapter;
afterEach(() => {
  axios.defaults.adapter = originalAdapter;
});

// A search term the served list has no rows for.
const NO_MATCH_SEARCH = "no-such-item";

// Serves the list at `url`: 2 Voice rows, no Chat rows, no rows for
// NO_MATCH_SEARCH and 26 rows of any type, so the unfiltered list has a
// second page.
export function renderList(table, url) {
  const adapter = vi.fn(async (config) => {
    const { agent_type, search, page, limit } = config.params;
    const typeCount = { voice: 2, text: 0 }[agent_type] ?? 26;
    const count = search === NO_MATCH_SEARCH ? 0 : typeCount;
    const offset = (page - 1) * limit;
    const results = Array.from(
      { length: Math.max(0, Math.min(limit, count - offset)) },
      (_, i) => ({
        id: `00000000-0000-4000-8000-${String(offset + i).padStart(12, "0")}`,
        name: `Item ${offset + i}`,
        ...(url === "/simulate/scenarios/" && { source: "Sample" }),
      }),
    );
    return { config, status: 200, data: { count, results } };
  });
  axios.defaults.adapter = adapter;
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <MemoryRouter>
      <HelmetProvider>
        <QueryClientProvider client={client}>{table}</QueryClientProvider>
      </HelmetProvider>
    </MemoryRouter>,
  );
  return adapter;
}

// axios leaves undefined params out of the URL, so only defined ones are sent.
const sentParams = (params) =>
  Object.fromEntries(
    Object.entries(params).filter(([, value]) => value !== undefined),
  );

// Checks that the last request went to `url` with the default params,
// `extraParams` and then `params`.
const requestChecker = (adapter, url, extraParams) => (params) => {
  const [config] = adapter.mock.lastCall;
  expect(config.url).toBe(url);
  expect(sentParams(config.params)).toStrictEqual({
    limit: 25,
    search: "",
    ...extraParams,
    ...params,
  });
};

// The search box waits 500 ms after typing before it requests the list.
const SEARCH_WAIT = { timeout: 3000 };

// Walks one list through the type filter: paging, Voice, All agent types, a
// type with no matches, then Clear filters.
export async function checkAgentTypeFilter(
  table,
  url,
  { extraParams = {}, noResultsTitle },
) {
  const adapter = renderList(table, url);

  const filter = () => screen.getByRole("combobox", { name: "Agent type" });
  const pick = async (name) => {
    fireEvent.mouseDown(filter());
    const listbox = await screen.findByRole("listbox");
    fireEvent.click(within(listbox).getByRole("option", { name }));
    // The open menu hides the page from role queries until it closes.
    await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
    expect(filter()).toHaveTextContent(name);
  };
  const expectRequest = requestChecker(adapter, url, extraParams);

  await screen.findByText("1–25 of 26");
  expectRequest({ page: 1 });
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByText("26–26 of 26");
  expectRequest({ page: 2 });

  // Picking a type returns to the first page and sends that type.
  expect(filter()).toHaveTextContent("All agent types");
  await pick("Voice");
  await screen.findByText("1–2 of 2");
  expectRequest({ page: 1, agent_type: "voice" });

  // "All agent types" sends no type.
  await pick("All agent types");
  await screen.findByText("1–25 of 26");
  await waitFor(() => expectRequest({ page: 1 }));

  // A type with no matches keeps the toolbar and offers Clear filters.
  await pick("Chat");
  await screen.findByText(noResultsTitle);
  expect(screen.getByText("0 of 0")).toBeInTheDocument();
  expectRequest({ page: 1, agent_type: "text" });

  fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(filter()).toHaveTextContent("All agent types");
  await screen.findByText("1–25 of 26");
  expect(screen.queryByText(noResultsTitle)).toBeNull();
  await waitFor(() => expectRequest({ page: 1 }));
}

// Searches one list for a term with no matches, then uses Clear filters: the
// search box empties and the whole list comes back.
export async function checkSearchClear(
  table,
  url,
  { extraParams = {}, noResultsTitle },
) {
  const adapter = renderList(table, url);
  const expectRequest = requestChecker(adapter, url, extraParams);
  const searchBox = () => screen.getByPlaceholderText("Search");

  await screen.findByText("1–25 of 26");
  expectRequest({ page: 1 });

  // A search with no matches keeps the toolbar and offers Clear filters.
  fireEvent.change(searchBox(), { target: { value: NO_MATCH_SEARCH } });
  await screen.findByText(noResultsTitle, {}, SEARCH_WAIT);
  expect(screen.getByText("0 of 0")).toBeInTheDocument();
  expect(searchBox()).toHaveValue(NO_MATCH_SEARCH);
  expectRequest({ page: 1, search: NO_MATCH_SEARCH });

  fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
  expect(searchBox()).toHaveValue("");
  await screen.findByText("1–25 of 26", {}, SEARCH_WAIT);
  expect(screen.queryByText(noResultsTitle)).toBeNull();
  await waitFor(() => expectRequest({ page: 1 }), SEARCH_WAIT);
}
