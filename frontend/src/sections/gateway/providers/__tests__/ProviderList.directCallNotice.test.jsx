// The rows say each key is shared with Evals and Prompts; those calls skip
// the gateway, so the list says logs, budgets and guardrails do not apply.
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

const row = { id: "openai", name: "openai", displayName: "OpenAI" };
const list = (rows) => (
  <ProviderList rows={rows} loading={false} gatewayId="default" canWrite />
);

describe("Providers list: direct provider calls", () => {
  it("warns that Prompts and Evals calls bypass the gateway", () => {
    render(list([{ ...row, status: "healthy", models: ["gpt-4o"] }]));
    expect(screen.getByTestId("provider-meta-openai")).toHaveTextContent("Prompts");
    const notice = screen.getByTestId("providers-direct-call-notice");
    expect(notice).toHaveTextContent(DIRECT_PROVIDER_CALL_NOTICE);
  });

  it("shows no notice before any provider key is added", () => {
    render(list([]));
    expect(screen.queryByTestId("providers-direct-call-notice")).toBeNull();
  });
});
