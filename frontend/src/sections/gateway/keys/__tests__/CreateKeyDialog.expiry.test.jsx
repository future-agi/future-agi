import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import CreateKeyDialog from "../CreateKeyDialog";

vi.mock("src/utils/axios", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    default: {
      post: vi.fn(),
      get: vi.fn(),
    },
  };
});
vi.mock("../useKeyAccessOptions", () => ({
  useKeyAccessOptions: () => ({ modelOptions: [] }),
}));
vi.mock("../AllowedProvidersField", () => ({ default: () => null }));

function renderDialog(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const wrap = (nextProps) => (
    <QueryClientProvider client={client}>
      <CreateKeyDialog
        open
        onClose={vi.fn()}
        onCreated={vi.fn()}
        gatewayId="default"
        {...nextProps}
      />
    </QueryClientProvider>
  );
  const view = render(wrap(props));
  return {
    ...view,
    rerenderDialog: (nextProps) => view.rerender(wrap(nextProps)),
  };
}

async function typeExpiry(keys) {
  const user = userEvent.setup();
  const field = screen.getByLabelText("Expiry");
  await user.click(field);
  await user.keyboard(keys);
}

beforeEach(() => {
  axios.post.mockReset();
  axios.post.mockResolvedValue({
    data: {
      result: {
        id: "key-1",
        name: "Deploy key",
        key: "synthetic-created-value",
        allowed_models: [],
        allowed_providers: [],
      },
    },
  });
});

describe("CreateKeyDialog optional expiry", () => {
  it("submits expires_at as ISO when a future expiry is entered", async () => {
    const onCreated = vi.fn();
    renderDialog({ onCreated });

    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "Deploy key" },
    });
    await typeExpiry("070220991122AM");
    const instant = new Date(2099, 6, 2, 11, 22).toISOString();
    expect(document.querySelector("time")).toHaveAttribute("datetime", instant);

    fireEvent.click(screen.getByRole("button", { name: "Create key" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).toMatchObject({
      name: "Deploy key",
      expires_at: instant,
    });
  });

  it("omits expires_at from the payload when no expiry is set", async () => {
    renderDialog();

    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "No-expiry key" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create key" }));

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("expires_at");
  });

  it("blocks a past expiry and allows clearing it back to no expiry", async () => {
    renderDialog();

    fireEvent.change(screen.getByRole("textbox", { name: /Name/ }), {
      target: { value: "Past key" },
    });
    await typeExpiry("010120001200AM");
    expect(screen.getByText("Choose a future expiry.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create key" })).toBeDisabled();
    expect(axios.post).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Clear expiry" }));
    expect(screen.getByLabelText("Expiry")).toHaveValue("");
    expect(screen.getByRole("button", { name: "Create key" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Create key" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("expires_at");
  });

  it("resets expiry when the dialog closes and reopens", async () => {
    const view = renderDialog();

    await typeExpiry("070220991122AM");
    expect(screen.getByLabelText("Expiry")).not.toHaveValue("");

    view.rerenderDialog({ open: false });
    view.rerenderDialog({ open: true });

    expect(screen.getByLabelText("Expiry")).toHaveValue("");
  });
});
