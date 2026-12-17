import React from "react";
import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitForElementToBeRemoved,
} from "src/utils/test-utils";

import ProviderList from "../ProviderList";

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
  displayName: "OpenAI",
  status: "healthy",
  baseUrl: "https://api.openai.com",
  apiFormat: "chat",
  models: ["gpt-4o"],
  config: {},
};

describe("Remove provider confirm while it closes", () => {
  it("keeps its consequence line, the name field and a disabled Remove provider until it is gone", async () => {
    render(
      <ProviderList rows={[row]} loading={false} gatewayId="d" canWrite />,
    );
    fireEvent.click(
      screen.getByRole("button", { name: "More actions for provider openai" }),
    );
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Remove provider openai" }),
    );
    const dialog = screen.getByRole("dialog");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));

    // Still fading out: the copy and the guard stay as they were.
    expect(dialog).toBeInTheDocument();
    expect(dialog.textContent).toMatch(/cannot be undone/i);
    expect(
      screen.getByLabelText('Type "OpenAI" to confirm'),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Remove provider", hidden: true }),
    ).toBeDisabled();

    await waitForElementToBeRemoved(dialog);
  });
});
