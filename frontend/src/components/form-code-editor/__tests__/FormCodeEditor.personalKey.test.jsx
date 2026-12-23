/* eslint-disable react/prop-types */
import React, { useEffect } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { PersonalKeyContext } from "src/components/personal-key-snippet-context";
import { FormCodeEditor } from "../FormCodeEditor";

vi.mock("src/utils/copyToClipboard", () => ({ copyToClipboard: vi.fn() }));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Monaco reports a value set on a read-only editor to onChange.
vi.mock("@monaco-editor/react", () => ({
  Editor: function Editor({ value, onChange }) {
    useEffect(() => {
      onChange?.(value);
      // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [value]);
    return <pre data-testid="editor">{value}</pre>;
  },
}));

const TEMPLATE = 'FI_API_KEY="YOUR_API_KEY" FI_SECRET_KEY="YOUR_SECRET_KEY"';
const FILLED = 'FI_API_KEY="pk-live-123" FI_SECRET_KEY="sk-live-456"';
const PAIR = { apiKey: "pk-live-123", secretKey: "sk-live-456" };

function Snippet({ pair, readOnly = true }) {
  const { control, watch } = useForm({ defaultValues: { code: TEMPLATE } });
  return (
    <PersonalKeyContext.Provider value={{ pair }}>
      <FormCodeEditor control={control} fieldName="code" readOnly={readOnly} />
      <output data-testid="form-value">{watch("code")}</output>
    </PersonalKeyContext.Provider>
  );
}

const shown = () => screen.getByTestId("editor").textContent;
const formValue = () => screen.getByTestId("form-value").textContent;

describe("FormCodeEditor next to a personal key control", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("shows and copies the created key without saving it in the form", () => {
    const { rerender } = render(<Snippet pair={null} />);
    expect(shown()).toBe(TEMPLATE);

    rerender(<Snippet pair={PAIR} />);
    expect(shown()).toBe(FILLED);
    expect(formValue()).toBe(TEMPLATE);
    fireEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(copyToClipboard).toHaveBeenCalledWith(FILLED);

    rerender(<Snippet pair={null} />);
    expect(shown()).toBe(TEMPLATE);
  });

  it("keeps the snippet out of session replay", () => {
    render(<Snippet pair={PAIR} />);

    const editor = screen.getByTestId("editor");
    expect(editor.closest(".ph-no-capture")).not.toBeNull();
    expect(editor.closest("[data-sentry-block]")).not.toBeNull();
  });

  it("leaves an editable field as it is", () => {
    render(<Snippet pair={PAIR} readOnly={false} />);

    expect(shown()).toBe(TEMPLATE);
    expect(formValue()).toBe(TEMPLATE);
  });
});
