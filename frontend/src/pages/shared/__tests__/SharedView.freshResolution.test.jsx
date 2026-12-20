/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import SharedView from "../SharedView";

// The real resolve hook runs against a mocked transport, so these tests see
// exactly what the query cache would hand the page.
const mocks = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: mocks.get } };
});

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return { ...actual, useParams: () => ({ token: "synthetic-share-bearer" }) };
});

vi.mock("react-helmet-async", () => ({
  Helmet: ({ children }) => <>{children}</>,
}));

vi.mock("src/components/traceDetail/TraceTreeV2", () => ({
  default: () => <div>trace tree</div>,
}));

vi.mock("src/components/traceDetail/SpanDetailPane", () => ({
  default: () => <div>span detail</div>,
}));

const deferred = () => {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

const traceShare = {
  resource_type: "trace",
  resource_id: "trace-1234567890",
  data: {
    observation_spans: [
      {
        observation_span: {
          id: "span-1",
          trace: "trace-1234567890",
          name: "llm call",
        },
        children: [],
      },
    ],
  },
};
const resolveKey = ["shared-links", "resolve", "synthetic-share-bearer"];

// The app's defaults: data counts as fresh for 5s and stays cached for 1 min.
const makeClient = () =>
  new QueryClient({
    defaultOptions: {
      queries: { staleTime: 5 * 1000, gcTime: 60 * 1000, retry: false },
    },
  });

const renderView = (client) =>
  render(
    <QueryClientProvider client={client}>
      <SharedView />
    </QueryClientProvider>,
  );

beforeEach(() => {
  mocks.get.mockReset();
});

it("never renders a cached resolution the server now refuses", async () => {
  const client = makeClient();
  // A success from an earlier visit, still inside the app's freshness window.
  client.setQueryData(resolveKey, { data: traceShare });
  const request = deferred();
  mocks.get.mockReturnValue(request.promise);

  renderView(client);
  expect(screen.queryByText("trace tree")).not.toBeInTheDocument();
  await waitFor(() => expect(mocks.get).toHaveBeenCalledTimes(1));
  expect(screen.queryByText("trace tree")).not.toBeInTheDocument();

  await act(async () => request.reject({ statusCode: 410 }));
  expect(await screen.findByText("Link expired")).toBeInTheDocument();
  expect(
    screen.getByText("This link was revoked or has expired."),
  ).toBeInTheDocument();
  expect(screen.queryByText("trace tree")).not.toBeInTheDocument();
});

it("renders a resolution fetched by this visit", async () => {
  const client = makeClient();
  mocks.get.mockResolvedValue({ data: traceShare });

  renderView(client);
  expect(await screen.findByText("trace tree")).toBeInTheDocument();
  expect(mocks.get).toHaveBeenCalledTimes(1);
});

it("keeps no resolution cached once the page is left", async () => {
  const client = makeClient();
  mocks.get.mockResolvedValue({ data: traceShare });

  const view = renderView(client);
  expect(await screen.findByText("trace tree")).toBeInTheDocument();
  view.unmount();
  await waitFor(() => expect(client.getQueryData(resolveKey)).toBeUndefined());
});

it("shows the error screen when a later read is refused", async () => {
  const client = makeClient();
  mocks.get.mockResolvedValueOnce({ data: traceShare });

  renderView(client);
  expect(await screen.findByText("trace tree")).toBeInTheDocument();
  mocks.get.mockRejectedValueOnce({ statusCode: 403 });
  await act(async () => client.refetchQueries({ queryKey: resolveKey }));
  expect(await screen.findByText("Access denied")).toBeInTheDocument();
  expect(screen.queryByText("trace tree")).not.toBeInTheDocument();
});
