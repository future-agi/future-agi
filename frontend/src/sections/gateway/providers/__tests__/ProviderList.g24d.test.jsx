import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";

import ProviderList from "../ProviderList";
import ProviderCards from "../ProviderCards";
import ProviderDetailDrawer from "../ProviderDetailDrawer";

vi.mock("ag-grid-react", async () => await import("./grid-mock"));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => false }));
vi.mock("../hooks/useGatewayConfig", () => ({
  isSavedButNotApplied: () => false,
  useRemoveProvider: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("../AddProviderDialog", () => ({ default: () => null }));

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

describe("Providers (G24d)", () => {
  it("prints no Copy reference per row", () => {
    render(
      <ProviderList
        rows={[row, { ...row, id: "b", name: "b" }]}
        loading={false}
        gatewayId="d"
        canWrite
      />,
    );
    expect(
      screen.queryAllByRole("button", { name: "Copy reference" }),
    ).toHaveLength(0);
  });

  it("cards do not print the raw id", () => {
    render(
      <ProviderCards
        rows={[row]}
        canWrite
        onOpen={vi.fn()}
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    expect(screen.queryByText("openai")).toBeNull();
  });

  it("the drawer has one Copy reference and no raw id", () => {
    render(
      <ProviderDetailDrawer
        row={row}
        onClose={vi.fn()}
        canWrite
        onEdit={vi.fn()}
        onRemove={vi.fn()}
      />,
    );
    expect(screen.queryByText(/^openai/)).toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Copy reference" }),
    ).toHaveLength(1);
  });

  it("Remove provider follows the destructive confirm", () => {
    render(
      <ProviderList rows={[row]} loading={false} gatewayId="d" canWrite />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Remove provider openai" }),
    );
    const dialog = screen.getByRole("dialog");
    expect(screen.getByText("Remove provider?")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
    expect(
      screen.getByLabelText('Type "OpenAI (prod)" to confirm'),
    ).toBeInTheDocument();
    expect(dialog.textContent).not.toMatch(/"openai"/);
    expect(
      screen.getByText(
        /disables and hides the provider so its models stop routing once the gateway reloads/i,
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/cannot be undone/i)).toBeNull();
  });
});
