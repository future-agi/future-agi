import React from "react";
import PropTypes from "prop-types";
import { useForm } from "react-hook-form";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import SaveNewAgentVersionModal from "../SaveNewAgentVersionModal";

const Harness = ({ onSubmit, onClose, error }) => {
  const { control, handleSubmit, formState } = useForm({
    defaultValues: { commitMessage: "" },
    resolver: async (values) =>
      values.commitMessage
        ? { values, errors: {} }
        : {
            values: {},
            errors: {
              commitMessage: { type: "required", message: "Say what changed" },
            },
          },
  });
  return (
    <SaveNewAgentVersionModal
      open
      onClose={onClose}
      control={control}
      handleSubmit={handleSubmit}
      onSubmit={onSubmit}
      isSubmitting={formState.isSubmitting}
      error={error}
    />
  );
};
Harness.propTypes = {
  onSubmit: PropTypes.func,
  onClose: PropTypes.func,
  error: PropTypes.string,
};

const setup = (onSubmit, error) => {
  const onClose = vi.fn();
  render(<Harness onSubmit={onSubmit} onClose={onClose} error={error} />);
  return onClose;
};
const save = () =>
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
const describeChange = () =>
  fireEvent.change(screen.getByLabelText(/Commit Message/), {
    target: { value: "New prompt" },
  });

describe("SaveNewAgentVersionModal", () => {
  it("stays open while the commit message is missing", async () => {
    const onSubmit = vi.fn();
    const onClose = setup(onSubmit);

    save();

    expect(await screen.findByText("Say what changed")).toBeVisible();
    expect(onSubmit).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("stays open with the error when the save fails", async () => {
    const onSubmit = vi.fn().mockResolvedValue(false);
    const onClose = setup(onSubmit, "Version could not be saved");
    describeChange();

    save();

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Save" })).toBeEnabled(),
    );
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Version could not be saved",
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("closes only once the version is saved", async () => {
    let finish;
    const onSubmit = vi.fn(() => new Promise((resolve) => (finish = resolve)));
    const onClose = setup(onSubmit);
    describeChange();

    save();
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(onClose).not.toHaveBeenCalled();

    finish(true);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });
});
