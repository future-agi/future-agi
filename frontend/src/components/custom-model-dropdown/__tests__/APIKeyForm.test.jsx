import React from "react";
import { describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import { fireEvent, render, screen } from "src/utils/test-utils";
import APIKeyForm from "../APIKeyForm";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-icon={icon} />,
}));

function Harness() {
  const { control } = useForm({ defaultValues: { key: "sk-secret-value" } });
  return <APIKeyForm control={control} fieldName="key" label="API Key" />;
}

describe("OME-1761 APIKeyForm key masking", () => {
  it("masks the API key input by default and toggles visibility", () => {
    render(<Harness />);

    const input = screen.getByLabelText("API Key");
    expect(input).toHaveAttribute("type", "password");

    const showBtn = screen.getByRole("button", { name: "Show API key" });
    fireEvent.click(showBtn);
    expect(input).toHaveAttribute("type", "text");

    const hideBtn = screen.getByRole("button", { name: "Hide API key" });
    fireEvent.click(hideBtn);
    expect(input).toHaveAttribute("type", "password");
  });
});
