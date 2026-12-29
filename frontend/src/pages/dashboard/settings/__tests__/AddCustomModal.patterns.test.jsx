import React from "react";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { expect, it, vi } from "vitest";
import AddCustomModal from "../AddCustomModal";

const mocks = vi.hoisted(() => ({ post: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, get: vi.fn(), patch: vi.fn() },
  endpoints: {
    settings: {
      customModal: {
        createCustomModal: "/custom_models/create/",
        editCustomModel: "/custom_models/edit/",
      },
    },
  },
}));
vi.mock("src/utils/Mixpanel", () => ({ trackEvent: vi.fn(), Events: {} }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));

async function change(label, value) {
  await act(async () =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } }),
  );
}

async function renderHttpModel(switchFromInvalid = false) {
  mocks.post
    .mockReset()
    .mockResolvedValue({ data: { data: { id: "created" } } });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <AddCustomModal open onClose={vi.fn()} onRefresh={vi.fn()} />
    </QueryClientProvider>,
  );
  if (switchFromInvalid) {
    fireEvent.click(screen.getByLabelText(/Model Provider/));
    fireEvent.click(await screen.findByText("Open AI", { exact: true }));
    await change("Also price models matching", "acme-?");
  }
  fireEvent.click(screen.getByLabelText("Configure Custom Model"));
  await change(/Model Name/, "acme-http");
  await change(/Input Token Cost Per Million Tokens/, "0");
  await change(/Output Token Cost Per Million Tokens/, "1.5");
  await change(/API Base URL/, "https://example.test/v1/chat/completions");
  await change("Custom Key", "x_api_key");
  await change("Custom Value", "test-placeholder");
  expect(screen.getByLabelText("Custom Value")).toHaveAttribute(
    "type",
    "password",
  );
  return screen.getByRole("button", { name: "Add custom model" });
}

it("creates an HTTP custom model with matching fields in the payload", async () => {
  const submit = await renderHttpModel();
  await change("Also price models matching", "acme-*");
  await change("Match priority", "7");
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.click(submit);
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
  expect(mocks.post.mock.calls[0][1]).toMatchObject({
    model_name: "acme-http",
    model_provider: "custom",
    match_pattern: "acme-*",
    match_priority: 7,
    input_token_cost: 0,
    output_token_cost: 1.5,
    config_json: { api_base: "https://example.test/v1/chat/completions" },
  });
});

it("keeps an invalid pattern visible and correctable after switching to HTTP", async () => {
  const submit = await renderHttpModel(true);
  expect(screen.getByLabelText("Also price models matching")).toHaveValue(
    "acme-?",
  );
  expect(submit).toBeDisabled();
  await change("Also price models matching", "acme-*");
  await waitFor(() => expect(submit).toBeEnabled());
});

it("creates a model with pattern and priority, validating both optional matching fields", async () => {
  mocks.post
    .mockReset()
    .mockResolvedValue({ data: { data: { id: "created" } } });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <AddCustomModal open onClose={vi.fn()} onRefresh={vi.fn()} />
    </QueryClientProvider>,
  );
  fireEvent.click(screen.getByLabelText(/Model Provider/));
  fireEvent.click(await screen.findByText("Open AI", { exact: true }));
  await change("Model Name", "acme-provider");
  await change("Input Token Cost Per Million Tokens", "0");
  await change("Output Token Cost Per Million Tokens", "1.5");
  await change("API Key", "test-placeholder");
  expect(screen.getByLabelText("Also price models matching")).toHaveValue("");
  expect(screen.getByLabelText("Match priority")).toHaveValue(0);
  await change("Also price models matching", "acme-?");
  const submit = screen.getByRole("button", { name: "Add custom model" });
  expect(submit).toBeDisabled();
  await change("Also price models matching", "acme-*");
  await change("Match priority", "2.5");
  expect(submit).toBeDisabled();
  await change("Match priority", "7");
  await waitFor(() => expect(submit).toBeEnabled());
  fireEvent.click(submit);
  await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));
  expect(mocks.post.mock.calls[0][1]).toMatchObject({
    model_name: "acme-provider",
    match_pattern: "acme-*",
    match_priority: 7,
    input_token_cost: 0,
    output_token_cost: 1.5,
  });
});
