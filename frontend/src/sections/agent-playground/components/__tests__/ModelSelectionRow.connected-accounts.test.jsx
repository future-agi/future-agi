/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { FormProvider, useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent } from "src/utils/test-utils";
import ModelSelectionRow from "../ModelSelectionRow";

const api = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: api };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));

function Harness() {
  const methods = useForm({ defaultValues: { modelConfig: { model: "" } } });
  return (
    <FormProvider {...methods}>
      <ModelSelectionRow
        modelConfig={{ model: "" }}
        isModelSelected={false}
        onModelChange={vi.fn()}
        onParamsClick={vi.fn()}
      />
    </FormProvider>
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  api.get.mockImplementation((url) => {
    if (url === "/agentcc/account-pools") {
      return Promise.resolve({
        data: {
          accounts: [
            {
              id: "a1",
              provider: "moonshot",
              label: "Kimi team",
              status: "active",
              models: ["kimi-k2"],
            },
          ],
        },
      });
    }
    if (url === "/agentcc/account-pools/models")
      return Promise.resolve({ data: { models: [] } });
    return Promise.resolve({ data: { results: [], result: [], next: null } });
  });
});

describe("Agent Playground model row — Connected Accounts", () => {
  it("offers connected-account models in the agent model dropdown and opens a test", async () => {
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <Harness />
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    await user.click(screen.getByText("Select Model"));
    const option = await screen.findByTestId(
      "connected-model-option-pool:moonshot/kimi-k2",
    );
    await user.click(option);
    expect(
      await screen.findByTestId("connected-account-test-dialog"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("connected-test-model-select")).toHaveValue(
      "pool:moonshot/kimi-k2",
    );
    expect(api.post).not.toHaveBeenCalled();
  });
});
