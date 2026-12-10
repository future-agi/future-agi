import type { ReactElement } from "react";
import type { InternalAxiosRequestConfig } from "axios";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeAll, expect, vi } from "vitest";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import axios from "src/utils/axios";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

// Shared by the Scenarios and Run Simulation agent type tests; not a test file
// itself. It answers list requests behind the real axios client, so every
// request still passes the API contract check, and it drives the agent type
// select. Each test file mocks the modules its page needs.

// Requests go through the real axios client, whose contract check would
// otherwise load the contract on the first request and hold that request back.
beforeAll(() => loadOpenApiContract());

const originalAdapter = axios.defaults.adapter;
afterEach(() => {
  axios.defaults.adapter = originalAdapter;
});

/** An agent_type the list APIs filter on. */
type AgentType = "voice" | "text";

// How the product names each agent_type.
const LABELS: Record<AgentType, string> = { voice: "Voice", text: "Chat" };

/** How many rows `makeRows` makes of each agent_type. */
export type AgentTypeCounts = Partial<Record<AgentType, number>>;

// What `makeRows` gives `toRow` for each row.
type RowFields = { id: string; name: string; agentType: AgentType };

// One row for `serveList`, with the agent_type it filters the row on.
type ListRow = { agentType: AgentType; row: unknown };

/**
 * A list of rows for `serveList`. `counts` maps an agent_type to how many rows
 * have it, in order; rows are named "Voice 1", "Chat 1" and so on.
 * `toRow({ id, name, agentType })` shapes one row for its endpoint.
 */
export function makeRows(
  counts: AgentTypeCounts,
  toRow: (fields: RowFields) => unknown,
): ListRow[] {
  const rows: ListRow[] = [];
  // Object.entries types its keys as strings; every key here is an agent_type.
  const entries = Object.entries(counts) as [AgentType, number][];
  for (const [agentType, count] of entries) {
    for (let n = 1; n <= count; n += 1) {
      const serial = String(rows.length + 1).padStart(12, "0");
      const id = `00000000-0000-4000-8000-${serial}`;
      const name = `${LABELS[agentType]} ${n}`;
      rows.push({ agentType, row: toRow({ id, name, agentType }) });
    }
  }
  return rows;
}

// The list query params `serveList` reads.
type ListParams = { agent_type?: string; page?: number; limit?: number };

/**
 * Answers list requests from `rows` the way the list APIs do: agent_type keeps
 * the rows of that type, then page and limit pick one page of them. Returns the
 * adapter; its calls are the requests sent.
 */
export function serveList(rows: ListRow[]) {
  const adapter = vi.fn(async (config: InternalAxiosRequestConfig) => {
    const {
      agent_type: agentType,
      page = 1,
      limit = 25,
    }: ListParams = config.params ?? {};
    const matches = rows.filter(
      (entry) => !agentType || entry.agentType === agentType,
    );
    const start = (page - 1) * limit;
    return {
      data: {
        count: matches.length,
        results: matches.slice(start, start + limit).map((entry) => entry.row),
      },
      status: 200,
      statusText: "OK",
      headers: {},
      config,
    };
  });
  axios.defaults.adapter = adapter;
  return adapter;
}

// The adapter `serveList` returns.
type ListAdapter = ReturnType<typeof serveList>;

/** Renders a list page with a fresh query cache. */
export function renderList(ui: ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <HelmetProvider>{ui}</HelmetProvider>
    </QueryClientProvider>,
  );
}

// The query a request puts on the wire: axios leaves undefined params out.
const sentParams = (
  config: InternalAxiosRequestConfig,
): Record<string, unknown> =>
  Object.fromEntries(
    Object.entries(config.params ?? {}).filter(
      ([, value]) => value !== undefined,
    ),
  );

/** The query params of every request sent so far, oldest first. */
export const sentRequests = (adapter: ListAdapter) =>
  adapter.mock.calls.map(([config]) => sentParams(config));

/** The last request went to `url` with exactly `params`. */
export function expectLastRequest(
  adapter: ListAdapter,
  url: string,
  params: Record<string, unknown>,
) {
  const lastCall = adapter.mock.lastCall;
  if (!lastCall) throw new Error("No request was sent");
  const [config] = lastCall;
  expect(config.url).toBe(url);
  expect(sentParams(config)).toStrictEqual(params);
}

/**
 * What the table shows: its rows' names, or its empty message once a load
 * finds nothing. Reads the table stub each test file puts in place of
 * DataTable: a list named "Rows".
 */
export const tableText = () =>
  within(screen.getByRole("list", { name: "Rows" }))
    .queryAllByRole("listitem")
    .map((item) => item.textContent);

export const agentTypeSelect = () =>
  screen.getByRole("combobox", { name: "Agent type" });

/**
 * Opens the agent type select and picks `label`. Waits for the menu to close,
 * since an open menu hides the rest of the page from role queries.
 */
export async function pickAgentType(label: string) {
  fireEvent.mouseDown(agentTypeSelect());
  const listbox = await screen.findByRole("listbox");
  fireEvent.click(within(listbox).getByRole("option", { name: label }));
  await waitFor(() => expect(screen.queryByRole("listbox")).toBeNull());
  expect(agentTypeSelect()).toHaveTextContent(label);
}
