// A refused channel is said once, by the form: no pop-up beside it, neither
// the app-wide one with the API's own setting name nor a second of the form's.
import React from "react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";
import CreateChannelDialog from "./CreateChannelDialog";

const { snackbar, post } = vi.hoisted(() => ({
  snackbar: vi.fn(),
  post: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => snackbar(...args),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: (...args) => post(...args) },
  };
});

// The 400 of update-config, as src/utils/axios.js rejects with it: the
// response body plus statusCode.
const REFUSAL = "alerting.channels[0].url must be an https URL";
const refused = {
  status: false,
  type: "validation_error",
  code: "invalid",
  detail: REFUSAL,
  message: REFUSAL,
  error: REFUSAL,
  result: REFUSAL,
  statusCode: 400,
};

describe("CreateChannelDialog: a refused channel", () => {
  beforeEach(() => {
    snackbar.mockClear();
    post.mockReset();
  });

  it("shows only the form's own sentence", async () => {
    post.mockRejectedValue(refused);
    const onClose = vi.fn();
    const user = userEvent.setup();
    const client = new QueryClient({
      defaultOptions: { mutations: { retry: false } },
      mutationCache: new MutationCache({ onError: handleError }),
    });
    render(
      <QueryClientProvider client={client}>
        <CreateChannelDialog open onClose={onClose} gatewayId="default" />
      </QueryClientProvider>,
    );
    await user.type(screen.getByLabelText(/Channel name/), "ops");
    await user.type(screen.getByLabelText(/URL/), "http://11.23.0.20/reply");
    await user.click(screen.getByRole("button", { name: "Add channel" }));

    expect((await screen.findByRole("alert")).textContent).toBe(
      "The URL must be an https URL",
    );
    expect(post).toHaveBeenCalledTimes(1);
    expect(snackbar).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
