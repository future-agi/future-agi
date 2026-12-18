import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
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

  it("reveals the masked API key only after the visibility toggle is pressed", () => {
    render(<Harness label="Provider API Key" placeholder="sk-..." />);
    const input = screen.getByPlaceholderText("sk-...");
    const toggle = screen.getByRole("button", {
      name: "Show Provider API Key",
    });

    expect(input).toHaveAttribute("type", "password");
    fireEvent.click(toggle);
    expect(input).toHaveAttribute("type", "text");
    expect(
      screen.getByRole("button", { name: "Hide Provider API Key" }),
    ).toBeInTheDocument();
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
