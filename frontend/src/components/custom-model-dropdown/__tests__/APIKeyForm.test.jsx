import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import APIKeyForm from "../APIKeyForm";

function FormWrapper(props) {
  const { control } = useForm({ defaultValues: { api_key: "sk-secret" } });
  return (
    <ThemeProvider theme={createTheme()}>
      <APIKeyForm
        control={control}
        fieldName="api_key"
        label="API Key"
        placeholder="Enter API key"
        {...props}
      />
    </ThemeProvider>
  );
}

describe("APIKeyForm masking", () => {
  it("renders provider key input as password by default and toggles reveal", () => {
    render(<FormWrapper />);
    const input = screen.getByPlaceholderText("Enter API key");
    expect(input).toHaveAttribute("type", "password");

    const toggle = screen.getByRole("button", { name: "Show API key" });
    fireEvent.click(toggle);
    expect(input).toHaveAttribute("type", "text");

    fireEvent.click(screen.getByRole("button", { name: "Hide API key" }));
    expect(input).toHaveAttribute("type", "password");
  });

  it("keeps a text field readable, with no show/hide button", () => {
    render(<FormWrapper fieldType="text" placeholder="https://example.com" />);
    const input = screen.getByPlaceholderText("https://example.com");
    expect(input).toHaveAttribute("type", "text");
    expect(
      screen.queryByRole("button", { name: /API key/ }),
    ).not.toBeInTheDocument();
  });
});
