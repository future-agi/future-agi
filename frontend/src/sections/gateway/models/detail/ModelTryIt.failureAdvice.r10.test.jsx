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
const LOGS = `/dashboard/gateway/logs?request_id=${REQUEST_ID}`;
const row = {
  id: "openai/model-a",
  type: "chat",
  access: ACCESS.MANAGED,
  managedOn: true,
  ownRoutes: [],
  model: {},
};
const sse = (event, data) =>
  `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

beforeEach(() => {
  post.mockReset();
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

// The request may have reached the provider: the only advice on the page is
// to check Logs, given once, with one Check Logs link.
function expectOneLogsAdvice(alert) {
  expect(document.body).not.toHaveTextContent(/try again/i);
  expect(
    screen.queryByRole("button", { name: /try again/i }),
  ).not.toBeInTheDocument();
  expect(
    document.body.textContent.match(/before running it again/g),
  ).toHaveLength(1);
  expect(
    screen.queryByRole("link", { name: "View in logs" }),
  ).not.toBeInTheDocument();
  const links = screen.getAllByRole("link", { name: "Check Logs" });
  expect(links).toHaveLength(1);
  expect(alert).toContainElement(links[0]);
  expect(links[0]).toHaveAttribute("href", LOGS);
}

describe("Try it failure advice", () => {
  it("gives only the check-Logs advice when a provider error may have run", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          status_code: 502,
          body: { error: { message: "upstream provider timed out" } },
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        },
      },
    });
    const alert = await run();
    expect(alert).toHaveTextContent(
      "The request may have reached the provider.",
    );
    expectOneLogsAdvice(alert);
  });

  it("gives only the check-Logs advice when a rejected request may have run", async () => {
    post.mockRejectedValue({
      response: {
        status: 500,
        data: { error: { message: "Gateway request failed." } },
        headers: { "x-request-id": REQUEST_ID },
      },
    });
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent(
      "The request may have reached the provider.",
    );
    expectOneLogsAdvice(alert);
  });

  it("labels a cut stream's partial answer incomplete and gives one piece of advice", async () => {
    post.mockResolvedValue({
      data:
        sse("meta", {
          status_code: 200,
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        }) + sse("delta", { content: "Hello, I was about to" }),
    });
    const alert = await run({ stream: true });
    expectOneLogsAdvice(alert);
    const label = screen.getByText("Incomplete answer: the stream stopped");
    const answer = screen.getByRole("region", {
      name: "Incomplete answer: the stream stopped",
    });
    expect(answer).toHaveTextContent("Hello, I was about to");
    expect(answer).toContainElement(label);
    // The partial answer comes straight after the failure, before diagnostics.
    const diagnostics = screen.getByText("Request diagnostics");
    expect(
      answer.compareDocumentPosition(diagnostics) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    // Long words wrap instead of pushing the page sideways at narrow widths.
    expect(
      getComputedStyle(within(answer).getByText("Hello, I was about to"))
        .overflowWrap || getComputedStyle(answer).overflowWrap,
    ).toBe("anywhere");
  });

  it("labels the partial answer when the stream breaks with an error event", async () => {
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
    expectOneLogsAdvice(alert);
    expect(
      screen.getByRole("region", {
        name: "Incomplete answer: the stream stopped",
      }),
    ).toHaveTextContent("The sea");
  });

  it("gives no check-Logs advice when the gateway refused the request", async () => {
    post.mockRejectedValue({
      response: {
        status: 401,
        data: { error: { message: "Invalid API key." } },
        headers: {},
      },
    });
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent("The gateway refused the request.");
    expect(alert).not.toHaveTextContent("may have reached the provider");
    expect(screen.queryByText(/before running it again/)).toBeNull();
    expect(screen.queryByRole("link", { name: "Check Logs" })).toBeNull();
  });
});

// The phone case: the connection drops after the gateway's meta (with the
// request id) and some words arrived, so the stream request itself rejects
// with a transport error while the kept answer is still ok.
const PARTIAL = "Hello, I was about to";
const transportError = (message, transportCode) => ({
  message,
  statusCode: undefined,
  transportCode,
  responseHeaders: { "x-request-id": undefined },
});
function dropMidStream(error) {
  post.mockImplementation((url, body, config) => {
    config.onDownloadProgress({
      event: {
        target: {
          responseText:
            sse("meta", {
              status_code: 200,
              guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
            }) + sse("delta", { content: PARTIAL }),
        },
      },
    });
    return Promise.reject(error);
  });
}

describe("Try it connection dropped mid-answer", () => {
  it("leaves the alert's Check Logs as the one way to Logs", async () => {
    dropMidStream(transportError("Network Error", "ERR_NETWORK"));
    const alert = await run({ stream: true });
    expect(alert).toHaveTextContent(
      "The request may have reached the provider.",
    );
    expect(
      screen.queryByRole("link", { name: "View in logs" }),
    ).not.toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: "Check Logs" })).toHaveLength(1);
    expect(
      screen.queryAllByRole("button", { name: "Copy reference" }).length,
    ).toBeLessThanOrEqual(1);
  });

  it("points Check Logs and the reference at the request the stream started", async () => {
    dropMidStream(transportError("Network Error", "ERR_NETWORK"));
    const alert = await run({ stream: true });
    const link = within(alert).getByRole("link", { name: "Check Logs" });
    expect(link).toHaveAttribute("href", LOGS);
    expect(
      within(alert).getByRole("button", { name: "Copy reference" }),
    ).toBeInTheDocument();
  });

  it("shows the incomplete answer between the failure and its diagnostics", async () => {
    dropMidStream(transportError("Network Error", "ERR_NETWORK"));
    const alert = await run({ stream: true });
    const answer = screen.getByRole("region", {
      name: "Incomplete answer: the stream stopped",
    });
    expect(answer).toHaveTextContent(PARTIAL);
    const diagnostics = screen.getByText("Request diagnostics");
    const follows = (a, b) =>
      Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    expect(follows(alert, answer)).toBe(true);
    expect(follows(answer, diagnostics)).toBe(true);
  });

  it.each([
    ["Network Error", "ERR_NETWORK"],
    ["timeout of 30000ms exceeded", "ECONNABORTED"],
  ])(
    "says the connection closed instead of the raw %s text",
    async (message, code) => {
      dropMidStream(transportError(message, code));
      const alert = await run({ stream: true });
      expect(alert).toHaveTextContent(
        "The connection closed before the answer finished.",
      );
      expect(alert).not.toHaveTextContent(message);
    },
  );
});
