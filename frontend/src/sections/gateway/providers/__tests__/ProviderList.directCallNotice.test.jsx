// Platform calls on saved provider keys now route through the AI Gateway, so
// the former direct-call bypass disclosure must no longer be rendered.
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

const row = { id: "openai", name: "openai", displayName: "OpenAI" };
const list = (rows) => (
  <ProviderList rows={rows} loading={false} gatewayId="default" canWrite />
);

describe("Providers list: gateway-routed platform calls", () => {
  it("does not render the retired direct-call bypass notice when providers exist", () => {
    render(list([{ ...row, status: "healthy", models: ["gpt-4o"] }]));
    expect(screen.getByText("Prompts")).toBeInTheDocument();
    expect(screen.queryByTestId("providers-direct-call-notice")).toBeNull();
  });

  it("does not render the notice before any provider key is added", () => {
    render(list([]));
    expect(screen.queryByTestId("providers-direct-call-notice")).toBeNull();
  });
});
