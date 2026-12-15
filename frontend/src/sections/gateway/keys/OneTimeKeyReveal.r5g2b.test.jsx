import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import OneTimeKeyReveal from "./OneTimeKeyReveal";

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useProviderHealth: () => ({
    isLoading: false,
    data: {
      providers: [
        {
          id: "openai",
          name: "OpenAI",
          pushed: true,
          healthy: true,
          status: "healthy",
          models: ["gpt-4o"],
        },
      ],
    },
  }),
}));
vi.mock("../models/hooks/useManagedModels", () => ({
  useManagedModelsStatus: () => ({ data: undefined }),
  useManagedCatalog: () => ({ data: undefined }),
}));

const reveal = {
  name: "k",
  secret: "fa-test",
  gatewayKeyId: "k1",
  notes: [],
  allowedModels: [],
  allowedProviders: [],
};

describe("OneTimeKeyReveal (r5g2b)", () => {
  it("lists the model by its name and provider, not the route id", () => {
    render(
      <OneTimeKeyReveal
        reveal={reveal}
        baseUrl="https://g.example.test/v1"
        requestBaseUrl="https://g.example.test/v1"
        gatewayId="gw"
        onDone={() => {}}
      />,
    );
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Model for first request" }),
    );
    const list = within(screen.getByRole("listbox"));
    const options = list.getAllByRole("option").map((o) => o.textContent);
    expect(options.some((text) => text.includes("gpt-4o"))).toBe(true);
    expect(options.some((text) => text.includes("openai/"))).toBe(false);
  });
});
