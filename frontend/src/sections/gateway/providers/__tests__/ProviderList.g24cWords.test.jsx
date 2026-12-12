import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import ProviderList from "../ProviderList";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));
vi.mock("../ProviderDetailDrawer", () => ({ default: () => null }));

const row = {
  id: "openai",
  name: "openai",
  displayName: "OpenAI (prod)",
  status: "healthy",
  baseUrl: "https://api.openai.com",
  apiFormat: "chat",
  models: ["gpt-4o"],
  config: {},
};

describe("Providers list (G24c words, A6)", () => {
  it("does not print the provider id", () => {
    render(
      <ProviderList
        rows={[row]}
        loading={false}
        gatewayId="default"
        canWrite
      />,
    );
    expect(screen.getByText("OpenAI (prod)")).toBeInTheDocument();
    expect(screen.queryByText("openai")).toBeNull();
  });
});
