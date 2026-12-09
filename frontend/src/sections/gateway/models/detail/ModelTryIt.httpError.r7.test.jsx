import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";

import { ACCESS } from "../catalogRows";
import ModelTryIt from "./ModelTryIt";
import { blockedWire } from "../../utils/__tests__/guardrailRefusalR7Fixtures";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post },
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQuery: () => ({ data: false }),
}));
vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));

const REQUEST_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV";
// These failures may have reached the provider, so the alert advises
// checking Logs instead of running the request again.
const SENTENCE = "The request may have reached the provider.";
const row = {
  id: "openai/model-a",
  type: "chat",
  access: ACCESS.MANAGED,
  managedOn: true,
  ownRoutes: [],
  model: {},
};

let writeText;
beforeEach(() => {
  post.mockReset();
  writeText = vi.fn().mockResolvedValue();
  Object.defineProperty(navigator, "clipboard", {
    value: { writeText },
    configurable: true,
  });
});
afterEach(cleanup);

async function run({ stream = false } = {}) {
  render(
    <MemoryRouter>
      <ModelTryIt row={row} gatewayId="gw-1" />
    </MemoryRouter>,
  );
  if (!stream) {
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Stream the answer" }),
    );
  }
  await userEvent.click(screen.getByRole("button", { name: "Run" }));
  const alert = await screen.findByRole("alert");
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Run" })).toBeEnabled(),
  );
  return alert;
}

function expectStatusBehindReference(alert, status, requestId) {
  expect(alert).not.toHaveTextContent(/HTTP/);
  expect(alert).not.toHaveTextContent(String(status));
  expect(document.body).not.toHaveTextContent(/HTTP \d/);
  if (requestId) expect(document.body).not.toHaveTextContent(requestId);
  // One Copy reference action for this failure, in the alert.
  expect(
    screen.getAllByRole("button", { name: "Copy reference" }),
  ).toHaveLength(1);
  within(alert).getByRole("button", { name: "Copy reference" }).click();
  expect(writeText).toHaveBeenCalledTimes(1);
  const copied = writeText.mock.calls[0][0];
  expect(copied).toContain(`HTTP status: ${status}`);
  if (requestId) expect(copied).toContain(`Request ID: ${requestId}`);
}

describe("Try it non-refusal HTTP error", () => {
  it("says the request may have reached the provider and copies the status and request id", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          status_code: 503,
          body: { error: { message: "Upstream unavailable." } },
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        },
      },
    });
    const alert = await run();
    expect(alert).toHaveTextContent(SENTENCE);
    expect(alert).not.toHaveTextContent("Request failed");
    expectStatusBehindReference(alert, 503, REQUEST_ID);
  });

  it("copies the status alone when there is no request id", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          status_code: 502,
          body: { error: { message: "Gateway request failed." } },
          guardrail_headers: {},
        },
      },
    });
    const alert = await run();
    expect(alert).toHaveTextContent(SENTENCE);
    expectStatusBehindReference(alert, 502);
    expect(writeText.mock.calls[0][0]).not.toContain("Request ID");
  });

  it("says the same when the request itself is rejected with a server error", async () => {
    post.mockRejectedValue({
      response: {
        status: 500,
        data: {
          error: { message: "Gateway request failed.", code: "upstream_5xx" },
        },
        headers: { "x-request-id": "console-request-77" },
      },
    });
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent(SENTENCE);
    expect(alert).not.toHaveTextContent("Request failed");
    expectStatusBehindReference(alert, 500, "console-request-77");
  });

  it("shows no Copy reference when there is nothing to copy", async () => {
    post.mockRejectedValue(new Error("Network Error"));
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent(SENTENCE);
    expect(alert).not.toHaveTextContent(/try again/i);
    expect(
      within(alert).queryByRole("button", { name: "Copy reference" }),
    ).toBeNull();
  });

  it("leaves a 200 status out of the reference when a stream fails after it began", async () => {
    const sse = (event, data) =>
      `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
    post.mockResolvedValue({
      data:
        sse("meta", {
          status_code: 200,
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        }) +
        sse("delta", { content: "The sea " }) +
        sse("error", { message: "Upstream stream broke." }),
    });
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent(SENTENCE);
    within(alert).getByRole("button", { name: "Copy reference" }).click();
    const copied = writeText.mock.calls[0][0];
    expect(copied).toContain(`Request ID: ${REQUEST_ID}`);
    expect(copied).not.toContain("HTTP status");
  });

  it("keeps a guardrail block's title and moves its status behind Copy reference", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          ...blockedWire(),
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        },
      },
    });
    const alert = await run();
    expect(alert).toHaveTextContent("Blocked by a guardrail");
    expectStatusBehindReference(alert, 403, REQUEST_ID);
  });
});
