// A refusal (FA declining on purpose) shows as a neutral card, not an error:
// the cause, the next step as an action or as copyable text, and the code.
import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import RefusalCard from "src/components/refusal";
import { parseRefusal } from "src/utils/refusal";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const lightTheme = createTheme({ palette: palette("light"), typography });
const darkTheme = createTheme({ palette: palette("dark"), typography });

const refusalFrom = (envelope) =>
  parseRefusal({
    response: {
      status: 409,
      data: { status: false, error: { type: "refusal", ...envelope } },
    },
  });

const REFUSAL = refusalFrom({
  kind: "input",
  code: "KEYS_NAME_TAKEN",
  cause: "An API key with this name already exists.",
  next: "Choose a different name for the key.",
});

function renderCard(props, theme = lightTheme) {
  return render(
    <ThemeProvider theme={theme}>
      <RefusalCard refusal={REFUSAL} {...props} />
    </ThemeProvider>,
  );
}

let clipboardDescriptor;
let writeText;

beforeEach(() => {
  clipboardDescriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  writeText = vi.fn(() => Promise.resolve());
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
});

afterEach(() => {
  if (clipboardDescriptor) {
    Object.defineProperty(navigator, "clipboard", clipboardDescriptor);
  } else {
    delete navigator.clipboard;
  }
});

describe("RefusalCard", () => {
  it("shows the cause, the next step and the code", () => {
    renderCard();
    expect(
      screen.getByText("An API key with this name already exists."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Choose a different name for the key."),
    ).toBeInTheDocument();
    expect(screen.getByText("KEYS_NAME_TAKEN")).toBeInTheDocument();
  });

  it("is a named region, never an alert", () => {
    renderCard();
    const region = screen.getByRole("region", { name: /refused/i });
    expect(region).toBeInTheDocument();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("uses the neutral status colours, not the danger ones", () => {
    renderCard();
    const region = screen.getByRole("region", { name: /refused/i });
    const neutral = lightTheme.palette.status.neutral;
    const danger = lightTheme.palette.status.danger;
    expect(region).toHaveStyle({ backgroundColor: neutral.bg });
    expect(region).toHaveStyle({ borderColor: neutral.border });
    expect(region).not.toHaveStyle({ backgroundColor: danger.bg });
    expect(region).not.toHaveStyle({ borderColor: danger.border });
  });

  it("uses the dark theme's neutral colours in dark mode", () => {
    renderCard({}, darkTheme);
    const region = screen.getByRole("region", { name: /refused/i });
    const neutral = darkTheme.palette.status.neutral;
    expect(neutral.bg).not.toBe(lightTheme.palette.status.neutral.bg);
    expect(region).toHaveStyle({ backgroundColor: neutral.bg });
    expect(
      screen.getByText("An API key with this name already exists."),
    ).toBeInTheDocument();
  });

  it("renders markup in the cause and next step as plain text", () => {
    const refusal = refusalFrom({
      kind: "policy",
      code: "KEYS_NAME_TAKEN",
      cause: "Name <b>x</b> is taken.",
      next: "See [the docs](https://example.com) <img src=x onerror=alert(1)>.",
    });
    const { container } = render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard refusal={refusal} />
      </ThemeProvider>,
    );
    expect(screen.getByText("Name <b>x</b> is taken.")).toBeInTheDocument();
    expect(
      screen.getByText(
        "See [the docs](https://example.com) <img src=x onerror=alert(1)>.",
      ),
    ).toBeInTheDocument();
    expect(container.querySelector("b")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(container.querySelector("a")).toBeNull();
  });

  it("copies the next step when no action is given", async () => {
    renderCard();
    fireEvent.click(screen.getByRole("button", { name: /copy next step/i }));
    await waitFor(() =>
      expect(writeText).toHaveBeenCalledWith(
        "Choose a different name for the key.",
      ),
    );
  });

  it("shows the next step as an action button when onAction is given", () => {
    const onAction = vi.fn();
    renderCard({ onAction, actionLabel: "Rename key" });
    expect(
      screen.queryByRole("button", { name: /copy next step/i }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Rename key" }));
    expect(onAction).toHaveBeenCalledTimes(1);
    expect(
      screen.getByText("Choose a different name for the key."),
    ).toBeInTheDocument();
  });

  it("wraps a long unbroken cause at the view width", () => {
    // The longest cause shown is 240 characters: past that it reads as the
    // code's fixed sentence (refusal text safety, src/utils/refusal.js).
    const long = "x".repeat(240);
    const refusal = refusalFrom({
      kind: "limit",
      code: "KEYS_NAME_TAKEN",
      cause: long,
      next: `y${"z".repeat(239)}`,
    });
    render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard refusal={refusal} />
      </ThemeProvider>,
    );
    const cause = screen.getByText(long);
    expect(cause).toHaveStyle({ overflowWrap: "anywhere" });
    expect(cause).not.toHaveStyle({ whiteSpace: "nowrap" });
    const region = screen.getByRole("region", { name: /refused/i });
    expect(region).toHaveStyle({ minWidth: "0" });
    expect(region.style.width).toBe("");
  });

  it("shows only vetted text for a refusal it is handed directly", () => {
    render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard
          refusal={{
            kind: "input",
            code: "KEYS_NAME_TAKEN",
            cause: "Traceback (most recent call last): KeyError 'name'",
            next: "SELECT * FROM accounts_apikey",
          }}
        />
      </ThemeProvider>,
    );
    expect(
      screen.getByText("You already have an API key with this name."),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Choose a different name for the new key, then create it again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/Traceback/)).toBeNull();
    expect(screen.queryByText(/SELECT/)).toBeNull();
  });

  it("shows the code's fixed sentence for an over-long cause", () => {
    const refusal = refusalFrom({
      kind: "input",
      code: "KEYS_NAME_TAKEN",
      cause: "x".repeat(241),
      next: "Choose a different name for the key.",
    });
    render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard refusal={refusal} />
      </ThemeProvider>,
    );
    expect(
      screen.getByText("You already have an API key with this name."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Choose a different name for the key."),
    ).toBeInTheDocument();
  });

  it("renders nothing for a 500 that carries a refusal envelope", () => {
    const refusal = parseRefusal({
      response: {
        status: 500,
        data: {
          error: {
            type: "refusal",
            kind: "input",
            code: "KEYS_NAME_TAKEN",
            cause: "An API key with this name already exists.",
            next: "Choose a different name for the key.",
          },
        },
      },
    });
    const { container } = render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard refusal={refusal} />
      </ThemeProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders nothing without a refusal", () => {
    const { container } = render(
      <ThemeProvider theme={lightTheme}>
        <RefusalCard refusal={null} />
      </ThemeProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });
});
