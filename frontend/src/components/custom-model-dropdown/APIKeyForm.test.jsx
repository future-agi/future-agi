import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import APIKeyForm from "./APIKeyForm";

function Harness(props) {
  const { control } = useForm({ defaultValues: { key: "" } });
  return (
    <ThemeProvider theme={createTheme()}>
      <APIKeyForm control={control} {...props} />
    </ThemeProvider>
  );
}

describe("APIKeyForm", () => {
  it("masks API key input as a password field by default", () => {
    render(<Harness label="Provider API Key" placeholder="sk-..." />);
    const input = screen.getByPlaceholderText("sk-...");
    expect(input).toHaveAttribute("type", "password");
    expect(input).toHaveAttribute("autocomplete", "off");
  });

  it("allows callers to override fieldType explicitly", () => {
    render(
      <Harness
        label="Endpoint URL"
        placeholder="https://example.com"
        fieldType="text"
      />,
    );
    const input = screen.getByPlaceholderText("https://example.com");
    expect(input).toHaveAttribute("type", "text");
  });
});
