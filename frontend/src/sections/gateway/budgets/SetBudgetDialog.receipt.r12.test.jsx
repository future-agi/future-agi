import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import { CARD_QUERY } from "../components/useCardLayout";
import SetBudgetDialog from "./SetBudgetDialog";

const { mutate, enqueueSnackbar } = vi.hoisted(() => ({
  mutate: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useSetBudget: () => ({ mutateAsync: mutate }),
}));
vi.mock("notistack", () => ({ enqueueSnackbar }));

afterEach(() => {
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

describe("The budget save receipt", () => {
  it("stays away from the phone header while confirming a save", async () => {
    let resolveSave;
    mutate.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSave = resolve;
        }),
    );
    vi.stubGlobal("matchMedia", (query) => ({
      matches: query === CARD_QUERY,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    }));
    const onClose = vi.fn();
    const budget = { level: "org_limit", limit: 100 };
    render(
      <SetBudgetDialog open gatewayId="gw" onClose={onClose} budget={budget} />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(mutate).toHaveBeenCalledOnce();

    const pending = screen.getByRole("button", { name: "Saving..." });
    expect(pending).toBeDisabled();
    fireEvent.click(pending);
    expect(mutate).toHaveBeenCalledOnce();
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    await act(async () => resolveSave());
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      'Budget "Organization" saved',
      expect.objectContaining({
        variant: "success",
        anchorOrigin: { vertical: "bottom", horizontal: "center" },
      }),
    );
    expect(onClose).toHaveBeenCalledOnce();
  });
});
