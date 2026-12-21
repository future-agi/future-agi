/* eslint-disable react/prop-types */
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import AddDescriptionForm from "../CreateSyntheticData/AddDescriptionForm";
import CreateSyntheticDatasetOptionModal from "../EditSyntheticData/CreateSyntheticDatasetOptionModal";
import {
  isSyntheticGenerationCanceled,
  SYNTHETIC_REQUEST_CANCELED_MESSAGE,
} from "../CreateSyntheticData/common";

vi.mock("../CreateDescriptions", () => ({
  default: () => <div data-testid="create-descriptions" />,
}));

vi.mock("src/components/custom-dialog/closable-dialog", () => ({
  default: ({ open, children }) => (open ? <div>{children}</div> : null),
}));

function AddDescriptionHarness({ isPending, onStop }) {
  const methods = useForm({
    defaultValues: {
      columns: [{ name: "prompt", description: "User prompt" }],
    },
  });
  return (
    <FormProvider {...methods}>
      <AddDescriptionForm
        control={methods.control}
        handleNextTab={vi.fn()}
        isPending={isPending}
        editMode={false}
        onStop={onStop}
      />
    </FormProvider>
  );
}

describe("Synthetic data Cancel request control", () => {
  it("detects canceled/aborted request errors", () => {
    expect(isSyntheticGenerationCanceled({ __CANCEL__: true })).toBe(true);
    expect(isSyntheticGenerationCanceled({ code: "ERR_CANCELED" })).toBe(true);
    expect(
      isSyntheticGenerationCanceled({
        message: "canceled",
        transportCode: "ERR_CANCELED",
      }),
    ).toBe(true);
    expect(isSyntheticGenerationCanceled({ name: "CanceledError" })).toBe(true);
    expect(isSyntheticGenerationCanceled({ name: "AbortError" })).toBe(true);
    expect(isSyntheticGenerationCanceled({ message: "Server error" })).toBe(
      false,
    );
    expect(isSyntheticGenerationCanceled(null)).toBe(false);
    expect(SYNTHETIC_REQUEST_CANCELED_MESSAGE).toMatch(
      /Request cancelled\..*generation may still be running/i,
    );
  });

  it("shows Cancel request in AddDescriptionForm only while pending and calls onStop", () => {
    const onStop = vi.fn();
    const { rerender } = render(
      <AddDescriptionHarness isPending={false} onStop={onStop} />,
    );

    expect(
      screen.queryByRole("button", { name: "Cancel request" }),
    ).not.toBeInTheDocument();

    rerender(<AddDescriptionHarness isPending onStop={onStop} />);
    const cancelButton = screen.getByRole("button", { name: "Cancel request" });
    expect(cancelButton).toBeEnabled();
    fireEvent.click(cancelButton);
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("replaces disabled Cancel with enabled Cancel request in CreateSyntheticDatasetOptionModal while loading", () => {
    const onStop = vi.fn();
    const { rerender } = render(
      <CreateSyntheticDatasetOptionModal
        open
        editMode
        isLoading={false}
        onClose={vi.fn()}
        onAction={vi.fn()}
        onStop={onStop}
      />,
    );

    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Cancel request" }),
    ).not.toBeInTheDocument();

    rerender(
      <CreateSyntheticDatasetOptionModal
        open
        editMode
        isLoading
        onClose={vi.fn()}
        onAction={vi.fn()}
        onStop={onStop}
      />,
    );

    const cancelButton = screen.getByRole("button", { name: "Cancel request" });
    expect(cancelButton).toBeEnabled();
    fireEvent.click(cancelButton);
    expect(onStop).toHaveBeenCalledTimes(1);
  });
});
