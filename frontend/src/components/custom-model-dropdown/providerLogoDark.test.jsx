import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import ModelButtonField from "./ModelButtonField";

vi.mock("src/components/iconify", () => ({ default: () => null }));

afterEach(cleanup);

const detail = {
  model_name: "gpt-5.5",
  providers: "openai",
  logoUrl: "/icons/settings/openai.png",
};

const mount = (mode) =>
  render(
    <ThemeProvider theme={createTheme({ palette: { mode } })}>
      <ModelButtonField
        value="gpt-5.5"
        modelDetail={detail}
        buttonTitle="Pick a model"
      />
    </ThemeProvider>,
  );

const mark = () => document.querySelector(".component-image");
const wrapperBackground = () =>
  document.querySelector(".component-image-wrapper")?.style.backgroundImage ??
  "";

describe("provider mark in dark", () => {
  it("has no placeholder square behind a transparent mark", () => {
    mount("dark");
    expect(mark()).not.toBeNull();
    expect(wrapperBackground()).not.toContain("placeholder.svg");
    expect(screen.getByText("gpt-5.5")).toBeInTheDocument();
  });

  it("turns the black OpenAI glyph light on a dark surface", () => {
    mount("dark");
    expect(getComputedStyle(mark()).filter).toMatch(/invert\(1\)/);
  });

  it("leaves the glyph as drawn on a light surface", () => {
    mount("light");
    expect(wrapperBackground()).not.toContain("placeholder.svg");
    expect(getComputedStyle(mark()).filter || "none").toBe("none");
  });
});
