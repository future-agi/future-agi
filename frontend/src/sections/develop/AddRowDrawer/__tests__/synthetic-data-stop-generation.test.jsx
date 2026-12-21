/* eslint-disable react/prop-types */
import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import AddDescriptionForm from "../CreateSyntheticData/AddDescriptionForm";
import CreateSyntheticDatasetOptionModal from "../EditSyntheticData/CreateSyntheticDatasetOptionModal";
import { isSyntheticGenerationCanceled } from "../CreateSyntheticData/common";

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

describe("Synthetic data Stop generation control", () => {
  it("detects canceled/aborted request errors", () => {
    expect(isSyntheticGenerationCanceled({ code: "ERR_CANCELED" })).toBe(true);
    expect(isSyntheticGenerationCanceled({ name: "CanceledError" })).toBe(true);
    expect(isSyntheticGenerationCanceled({ name: "AbortError" })).toBe(true);
    expect(isSyntheticGenerationCanceled({ message: "Server error" })).toBe(
      false,
    );
    expect(isSyntheticGenerationCanceled(null)).toBe(false);
  });

  it("shows Stop generation in AddDescriptionForm only while pending and calls onStop", () => {
    const onStop = vi.fn();
    const { rerender } = render(
      <AddDescriptionHarness isPending={false} onStop={onStop} />,
    );

    expect(
      screen.queryByRole("button", { name: "Stop generation" }),
    ).not.toBeInTheDocument();

    rerender(<AddDescriptionHarness isPending onStop={onStop} />);
    const stopButton = screen.getByRole("button", { name: "Stop generation" });
    expect(stopButton).toBeEnabled();
    fireEvent.click(stopButton);
    expect(onStop).toHaveBeenCalledTimes(1);
  });

  it("replaces disabled Cancel with enabled Stop generation in CreateSyntheticDatasetOptionModal while loading", () => {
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
      screen.queryByRole("button", { name: "Stop generation" }),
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

    const stopButton = screen.getByRole("button", { name: "Stop generation" });
    expect(stopButton).toBeEnabled();
    fireEvent.click(stopButton);
    expect(onStop).toHaveBeenCalledTimes(1);
  });
});
