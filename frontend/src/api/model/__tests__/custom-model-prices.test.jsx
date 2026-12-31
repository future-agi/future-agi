// The price estimates read every custom model of the organization, not only
// the 10 newest one page holds.
import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, expect, it, vi } from "vitest";
import { customModelPage, customModelRow } from "./customModelPages";

const mocks = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: mocks.get },
}));

import { endpoints } from "src/utils/axios";
import { useCustomPrices } from "src/sections/evals/alignment/alignmentApi";
import { useEngineCostInputs } from "src/sections/develop-detail/Experiment/useEngineCostInputs";

const CARDS = [];
let models;
let client;

const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // Newest first, as the server sorts them.
  models = Array.from({ length: 56 }, (_, i) =>
    customModelRow({
      id: `cm-${55 - i}`,
      user_model_id: `model-${55 - i}`,
      input_token_cost: 3,
      output_token_cost: 4,
    }),
  );
  mocks.get.mockImplementation(async (url, config) => {
    if (url !== endpoints.settings.customModal.getCustomModal) {
      throw new Error(`unexpected GET ${url}`);
    }
    return { data: customModelPage(models, config?.params) };
  });
});

it("prices the oldest custom model in the evaluation confirms, and a new one after refresh", async () => {
  const { result } = renderHook(() => useCustomPrices(), { wrapper });

  await waitFor(() =>
    expect(result.current.customPrices?.["model-0"]).toEqual([3, 4]),
  );
  models = [
    customModelRow({ id: "cm-new", user_model_id: "tuned-judge" }),
    ...models,
  ];
  await act(() => result.current.refresh());
  await waitFor(() =>
    expect(result.current.customPrices["tuned-judge"]).toEqual([1, 2]),
  );
});

it("prices the oldest custom model in the experiment estimate, and follows a price change", async () => {
  const { result } = renderHook(() => useEngineCostInputs(CARDS), { wrapper });

  await waitFor(() =>
    expect(result.current.customPrices["model-0"]).toEqual([3, 4]),
  );
  // As "Edit prices" on a model's card does it: the same row, other prices.
  models = models.map((model) =>
    model.id === "cm-0" ? { ...model, input_token_cost: 9 } : model,
  );
  await act(() => client.invalidateQueries({ queryKey: ["customModals"] }));
  await waitFor(() =>
    expect(result.current.customPrices["model-0"]).toEqual([9, 4]),
  );
});
