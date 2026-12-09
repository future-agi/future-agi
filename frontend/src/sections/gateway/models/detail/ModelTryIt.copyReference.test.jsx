import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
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
vi.mock("../../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: true }),
}));

const REQUEST_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV";
const row = {
  id: "openai/model-a",
  type: "chat",
  access: ACCESS.MANAGED,
  managedOn: true,
  ownRoutes: [],
  model: {},
};

beforeEach(() => post.mockReset());
afterEach(cleanup);

describe("Try it result: raw request id", () => {
  it("keeps the id off the screen and behind a Copy reference action", async () => {
    post.mockResolvedValue({
      data: {
        result: {
          status_code: 200,
          body: { choices: [{ message: { content: "Hello" } }], usage: {} },
          guardrail_headers: { "x-agentcc-request-id": REQUEST_ID },
        },
      },
    });
    render(
      <MemoryRouter>
        <ModelTryIt row={row} gatewayId="gw-1" />
      </MemoryRouter>,
    );
    await userEvent.click(
      screen.getByRole("checkbox", { name: "Stream the answer" }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Copy reference" }),
      ).toBeInTheDocument(),
    );
    expect(screen.getByRole("link", { name: "View in logs" })).toBeVisible();
    expect(screen.queryByText("Request id")).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(REQUEST_ID);
  });
});
