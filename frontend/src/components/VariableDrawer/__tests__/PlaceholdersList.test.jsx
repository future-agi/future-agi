import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import PlaceholdersList from "../PlaceholdersList";

vi.mock("src/sections/workbench/createPrompt/WorkbenchContext", () => {
  const context = {
    placeholders: [["context"]],
    placeholderData: {},
    setPlaceholderData: () => {},
  };
  return { usePromptWorkbenchContext: () => context };
});

vi.mock("../../form-code-editor", async () => {
  const { useController } = await import("react-hook-form");
  const PropTypes = (await import("prop-types")).default;
  const FormCodeEditor = ({ control, fieldName }) => {
    const { field } = useController({ control, name: fieldName });
    return (
      <textarea
        aria-label={fieldName}
        value={field.value ?? ""}
        onChange={(e) => field.onChange(e.target.value)}
      />
    );
  };
  FormCodeEditor.propTypes = {
    control: PropTypes.object,
    fieldName: PropTypes.string,
  };
  return { FormCodeEditor };
});

describe("PlaceholdersList", () => {
  it("reports the first Zod issue with its message index", async () => {
    render(<PlaceholdersList onValidationChange={vi.fn()} />);

    fireEvent.change(screen.getByLabelText("context"), {
      target: { value: '[{"type":"video"}]' },
    });

    expect(
      await screen.findByText(
        "Message 1: type must be one of: text, audio_url, pdf_url, image_url",
      ),
    ).toBeInTheDocument();
  });
});
