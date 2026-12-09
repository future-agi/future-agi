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
import { afterEach, expect, vi } from "vitest";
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

const originalAdapter = axios.defaults.adapter;
afterEach(() => {
  axios.defaults.adapter = originalAdapter;
});

// Serves the list at `url`: 2 Voice rows, no Chat rows and 26 rows of any
// type, so the unfiltered list has a second page.
export function renderList(table, url) {
  const adapter = vi.fn(async (config) => {
    const { agent_type, page, limit } = config.params;
    const count = { voice: 2, text: 0 }[agent_type] ?? 26;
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

export async function checkAgentTypeFilter(table, url, extraParams = {}) {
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
  const expectRequest = (params) => {
    const [config] = adapter.mock.lastCall;
    expect(config.url).toBe(url);
    expect(config.params).toStrictEqual({
      limit: 25,
      search: "",
      ...extraParams,
      ...params,
    });
  };

  await screen.findByText("1–25 of 26");
  expectRequest({ page: 1 });
  fireEvent.click(screen.getByRole("button", { name: "Next page" }));
  await screen.findByText("26–26 of 26");
  expectRequest({ page: 2 });

  expect(filter()).toHaveTextContent("All agent types");
  await pick("Voice");
  await screen.findByText("1–2 of 2");
  expectRequest({ page: 1, agent_type: "voice" });
  await pick("Chat");
  await screen.findByText(/^No (scenarios|tests) found$/);
  expect(screen.getByText("0 of 0")).toBeInTheDocument();
  expectRequest({ page: 1, agent_type: "text" });
  await pick("All agent types");
  await screen.findByText("1–25 of 26");
  await waitFor(() => expectRequest({ page: 1 }));
}
