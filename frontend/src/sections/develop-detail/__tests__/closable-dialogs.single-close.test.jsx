import React from "react";
import { describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ConfirmDeleteColumn from "../DataTab/DeleteColumn";
import PromptModalWrapper from "../RunPrompt/Modals/PromptModalWrapper";

const setDeleteColumn = vi.fn();

vi.mock("src/utils/axios", () => ({
  default: { delete: vi.fn() },
  endpoints: { develop: { deleteColumn: () => "/delete-column" } },
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../states", () => ({
  useDeleteColumnStore: () => ({
    deleteColumn: { id: "col-1", name: "Column 1" },
    setDeleteColumn,
  }),
}));
vi.mock("../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
}));

const withQueryClient = (ui) => (
  <QueryClientProvider client={new QueryClient()}>{ui}</QueryClientProvider>
);

describe("Datasets dialogs on ClosableDialog show one close cross", () => {
  it("DeleteColumn has a single close button that clears the column", () => {
    render(withQueryClient(<ConfirmDeleteColumn dataset="ds-1" />));

    const closeButtons = screen.getAllByRole("button", { name: /close/i });
    expect(closeButtons).toHaveLength(1);

    fireEvent.click(closeButtons[0]);
    expect(setDeleteColumn).toHaveBeenCalledWith(null);
  });

  it("PromptModalWrapper has a single close button that waits while loading", () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <PromptModalWrapper open title="Prompt" onClose={onClose} isLoading>
        <p>Body</p>
      </PromptModalWrapper>,
    );

    const closeButtons = screen.getAllByRole("button", { name: /close/i });
    expect(closeButtons).toHaveLength(1);

    fireEvent.click(closeButtons[0]);
    expect(onClose).not.toHaveBeenCalled();

    rerender(
      <PromptModalWrapper open title="Prompt" onClose={onClose}>
        <p>Body</p>
      </PromptModalWrapper>,
    );
    fireEvent.click(screen.getByRole("button", { name: /close/i }));
    expect(onClose).toHaveBeenCalledOnce();
  });
});
