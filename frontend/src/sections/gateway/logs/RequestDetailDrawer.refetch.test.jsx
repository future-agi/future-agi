import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import axiosInstance, { endpoints } from "src/utils/axios";
import {
  render,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import RequestDetailDrawer from "./RequestDetailDrawer";

vi.mock("../guardrails/FeedbackWidget", () => ({ default: () => null }));

const logId = "log-detail-id";
const queryKey = ["requestLogDetail", logId];
const cachedDetail = {
  result: {
    id: logId,
    request_id: "req-detail-reference",
    model: "cached-model",
    status_code: 200,
  },
};

const openCached = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  client.setQueryData(queryKey, cachedDetail);
  render(
    <QueryClientProvider client={client}>
      <RequestDetailDrawer open logId={logId} onClose={vi.fn()} />
    </QueryClientProvider>,
  );
  return client;
};

afterEach(() => vi.restoreAllMocks());

describe("Request detail revalidation", () => {
  it("shows the unavailable dialog when revalidation returns 404 with cached detail", async () => {
    let rejectFetch;
    const get = vi.spyOn(axiosInstance, "get").mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectFetch = reject;
      }),
    );
    const client = openCached();
    const previous = within(
      screen.getByRole("dialog", { name: "Request to cached-model" }),
    );
    expect(previous.getByRole("group", { name: "Summary" })).toBeVisible();
    expect(
      previous.getByRole("tablist", { name: "Request details" }),
    ).toBeVisible();
    expect(
      previous.getByRole("button", { name: "Copy request link" }),
    ).toBeVisible();
    expect(
      previous.getByRole("button", { name: "Copy reference" }),
    ).toBeVisible();
    expect(get).toHaveBeenCalledWith(endpoints.gateway.requestLogDetail(logId));

    rejectFetch({ statusCode: 404, message: "Request log not found" });
    await waitFor(() =>
      expect(client.getQueryState(queryKey)).toMatchObject({
        status: "error",
        fetchStatus: "idle",
        data: cachedDetail,
        error: { statusCode: 404 },
      }),
    );

    const dialog = within(
      await screen.findByRole("dialog", { name: "Request not found" }),
    );
    expect(
      dialog.getByText("This request is no longer available"),
    ).toBeVisible();
    expect(
      dialog.getByRole("button", { name: "Back to requests" }),
    ).toBeVisible();
    expect(
      dialog.queryByRole("group", { name: "Summary" }),
    ).not.toBeInTheDocument();
    expect(dialog.queryByRole("tablist")).not.toBeInTheDocument();
    expect(
      dialog.queryByRole("button", { name: /^Copy|Try again/ }),
    ).not.toBeInTheDocument();
    expect(get).toHaveBeenCalledTimes(1);
  });

  it("keeps cached detail and offers a retry when revalidation fails temporarily", async () => {
    const user = userEvent.setup();
    const get = vi.spyOn(axiosInstance, "get").mockRejectedValue({
      statusCode: 503,
      message: "Service unavailable",
    });
    const client = openCached();
    await waitFor(() =>
      expect(client.getQueryState(queryKey)).toMatchObject({
        status: "error",
        fetchStatus: "idle",
        data: cachedDetail,
        error: { statusCode: 503 },
      }),
    );

    const dialog = within(
      screen.getByRole("dialog", { name: "Request to cached-model" }),
    );
    const alert = await dialog.findByText(/could not be refreshed/i);
    expect(alert).toBeVisible();
    expect(alert).toHaveTextContent(/showing/i);
    expect(dialog.getByRole("group", { name: "Summary" })).toBeVisible();

    let resolveRetry;
    get.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveRetry = resolve;
      }),
    );
    const retry = dialog.getByRole("button", { name: "Try again" });
    await user.click(retry);
    await waitFor(() => expect(retry).toBeDisabled());
    resolveRetry({
      data: { result: { ...cachedDetail.result, model: "refreshed-model" } },
    });
    const refreshed = within(
      await screen.findByRole("dialog", { name: "Request to refreshed-model" }),
    );
    expect(
      refreshed.queryByText(/could not be refreshed/i),
    ).not.toBeInTheDocument();
    expect(refreshed.getByRole("group", { name: "Summary" })).toBeVisible();
  });
});
