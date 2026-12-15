// Each provider row says its key is shared with Evals and Prompts. Those
// calls go straight to the provider, so the list says that gateway logs,
// budgets and guardrails do not cover them.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";

import { DIRECT_PROVIDER_CALL_NOTICE } from "src/components/custom-model-dropdown/KeysHelper";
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
  displayName: "OpenAI",
  status: "healthy",
  baseUrl: "https://api.openai.com",
  apiFormat: "openai",
  models: ["gpt-4o"],
  config: {},
};

describe("Providers list: keys shared with Evals and Prompts", () => {
  it("says Evals and Prompts calls skip gateway logs, budgets and guardrails", () => {
    render(
      <ProviderList
        rows={[row]}
        loading={false}
        gatewayId="default"
        canWrite
      />,
    );
    expect(screen.getByText("Evals")).toBeInTheDocument();
    expect(screen.getByText("Prompts")).toBeInTheDocument();
    const notice = screen.getByTestId("providers-direct-call-notice");
    expect(notice).toHaveTextContent(DIRECT_PROVIDER_CALL_NOTICE);
    expect(notice).toHaveTextContent(/prompts, evals/i);
    expect(notice).toHaveTextContent(
      /logs, budgets and guardrails do not apply/i,
    );
  });

  it("shows no notice before any provider key is added", () => {
    render(
      <ProviderList rows={[]} loading={false} gatewayId="default" canWrite />,
    );
    expect(
      screen.queryByTestId("providers-direct-call-notice"),
    ).not.toBeInTheDocument();
  });
});
