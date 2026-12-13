import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "src/utils/test-utils";

vi.mock("src/sections/projects/LLMTracing/common", () => ({
  useProjectList: () => ({
    data: [{ id: "project-1", name: "support-bot" }],
    isLoading: false,
  }),
}));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/sections/common/CellMarkdown", () => ({ default: () => null }));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("../components/AlertTypeSelector", () => ({ default: () => null }));

import SelectProject from "src/sections/alerts/component/SelectProject";
import SelectAlertType from "../components/SelectAlertType";

// MUI's down("sm") query; a 390px phone matches it, a 1440 desktop does not.
const PHONE_QUERY = /max-width:\s*599\.95px/;

const useWidth = (phone) => {
  window.matchMedia.mockImplementation((query) => ({
    matches: phone && PHONE_QUERY.test(query),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

// Every CSS rule emotion inserted, as text.
const cssText = () =>
  Array.from(document.styleSheets)
    .flatMap((sheet) => Array.from(sheet.cssRules ?? []))
    .map((rule) => rule.cssText.replace(/\s+/g, ""))
    .join("\n");

const rulesFor = (el) => {
  const classes = Array.from(el.classList).map((c) => `.${c}`);
  const base = [];
  const media = [];
  for (const line of cssText().split("\n")) {
    if (!classes.some((c) => line.includes(`${c}{`))) continue;
    if (line.startsWith("@media")) media.push(line);
    else base.push(line);
  }
  return { base: base.join(""), media: media.join("") };
};

const renderPicker = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SelectProject
        open
        value="project-1"
        onChange={vi.fn()}
        onClose={vi.fn()}
        onAction={vi.fn()}
      />
    </QueryClientProvider>,
  );

const pickerPaper = () =>
  screen.getByRole("dialog").closest(".MuiDialog-paper") ??
  screen.getByRole("dialog");

const nextButton = () =>
  document.querySelector('[data-alert-project-action="next"]');

describe("Choose a project dialog on a phone", () => {
  beforeEach(() => useWidth(true));
  afterEach(() => useWidth(false));

  it("fills the screen instead of a 560px card wider than the phone", async () => {
    renderPicker();
    await waitFor(() =>
      expect(pickerPaper()).toHaveClass("MuiDialog-paperFullScreen"),
    );
    expect(rulesFor(pickerPaper()).base).not.toMatch(/min-width:560px/);
  });

  it("keeps Next in a footer outside the scrolling body", async () => {
    renderPicker();
    await waitFor(() =>
      expect(pickerPaper()).toHaveClass("MuiDialog-paperFullScreen"),
    );
    const body = pickerPaper().querySelector(".MuiDialogContent-root");
    expect(body).not.toBeNull();
    expect(body.contains(nextButton())).toBe(false);
    expect(nextButton().closest(".MuiDialogActions-root").parentElement).toBe(
      pickerPaper(),
    );
    expect(nextButton()).toBeEnabled();
  });
});

describe("Choose a project dialog on a desktop", () => {
  beforeEach(() => useWidth(false));

  it("stays the 560px centred card", () => {
    renderPicker();
    expect(pickerPaper()).not.toHaveClass("MuiDialog-paperFullScreen");
    expect(rulesFor(pickerPaper()).base).toMatch(/min-width:560px/);
    expect(rulesFor(pickerPaper()).base).toMatch(/max-width:560px/);
  });
});

describe("Alert type step", () => {
  it("stacks the type list above its preview below sm and sits side by side from sm up", () => {
    const { container } = render(
      <SelectAlertType
        alertType="count_of_errors"
        onChange={vi.fn()}
        onCancel={vi.fn()}
        handleNext={vi.fn()}
      />,
    );
    const root = container.firstElementChild;
    expect(
      root.contains(document.querySelector('[data-alert-type-action="next"]')),
    ).toBe(true);
    const { media } = rulesFor(root);
    expect(media).toMatch(
      /@media\(min-width:0px\)\{[^}]*flex-direction:column/,
    );
    expect(media).toMatch(/@media\(min-width:600px\)\{[^}]*flex-direction:row/);
  });
});
