// New experiment drawer, step 1: Your code is an offered card that opens
// the runner panel (it looks and behaves like the other offered cards), a
// greyed card (Voice agent before the server runs it) is muted next to it,
// and the drawer's subtitle reads in plain words.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import SourceCards from "../SourceCards";
import { STEP1_COPY } from "../catalog";
import { availabilityOfReport } from "../runSourceAvailability";

vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isSurfaceShown: () => true,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../BundledIcon", () => ({ default: () => null }));
vi.mock("../SourceLogo", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));
vi.mock(
  "src/sections/common/Connect/ConnectionPill",
  async (importOriginal) => ({
    ...(await importOriginal()),
    default: () => null,
  }),
);
vi.mock("src/api/develop/prompt", async (importOriginal) => ({
  ...(await importOriginal()),
  usePromptExecutions: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("src/api/experiment/use-get-agents", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetListOfAgents: () => ({ data: { pages: [] }, isPending: false }),
}));
vi.mock("../graphModels-g2", async (importOriginal) => ({
  ...(await importOriginal()),
  useGraphModels: () => ({ data: {}, isLoading: false }),
  withGraphModels: (graphs) => graphs,
}));

const TITLE = "Your code (SDK / CLI)";
const YES = { available: true, reason: null };
const READY = availabilityOfReport({
  workspace_id: "00000000-0000-4000-8000-000000000001",
  sources: { prompt: YES, agent: YES, http: YES, traces: YES },
});

afterEach(cleanup);

const renderCards = (onPickCard = vi.fn()) =>
  render(
    <SourceCards
      datasetKind="rows"
      query=""
      onQuery={vi.fn()}
      onPickCard={onPickCard}
      onPickEntry={vi.fn()}
      availability={READY}
    />,
  );

const codeCard = () =>
  within(screen.getByTestId("source-card-grid")).getByTestId(
    "source-card-code",
  );

describe("Your code card that opens the runner panel", () => {
  it("is offered, in the tab order, with its number key", () => {
    const onPickCard = vi.fn();
    renderCards(onPickCard);
    const card = codeCard();
    expect(card).toHaveAccessibleName(/^Your code \(SDK \/ CLI\)/);
    expect(card).not.toHaveAttribute("aria-disabled");
    expect(card).not.toHaveAttribute("data-disabled");
    expect(card).toHaveAttribute("tabindex", "0");
    expect(card).toHaveAttribute("aria-keyshortcuts", "6");
    fireEvent.click(card);
    expect(onPickCard).toHaveBeenCalledWith("code", card);
  });

  it("is drawn like an offered card while a greyed card is muted", () => {
    renderCards();
    const card = codeCard();
    const title = within(card).getByText(TITLE);
    const offered = within(screen.getByTestId("source-card-prompt")).getByText(
      "Prompt",
    );
    expect(getComputedStyle(title).color).toBe(getComputedStyle(offered).color);
    expect(within(card).getByTestId("card-logos-code")).toHaveStyle({
      opacity: "1",
    });
    expect(within(card).getByTestId("card-icon-code")).toHaveStyle({
      opacity: "1",
    });
    const greyed = screen.getByRole("button", { name: "Voice agent" });
    expect(greyed).toHaveAttribute("data-disabled", "true");
    expect(
      getComputedStyle(within(greyed).getByText("Voice agent")).color,
    ).not.toBe(getComputedStyle(offered).color);
    expect(within(greyed).getByTestId("card-logos-voice")).toHaveStyle({
      opacity: "0.5",
    });
    expect(within(greyed).getByTestId("card-icon-voice")).toHaveStyle({
      opacity: "0.5",
    });
  });

  it("OME-403: says in plain words what Your code supports", () => {
    renderCards();
    const card = codeCard();
    expect(
      within(card).getByText("Your Python or TypeScript agent, any framework."),
    ).toBeVisible();
    expect(card.textContent).not.toMatch(/not available/i);
    expect(card.textContent).not.toMatch(/deployment/i);
  });
});

describe("new experiment drawer subtitle", () => {
  it("reads in plain words", () => {
    expect(STEP1_COPY.subtitle).toBe(
      "Choose how to run your rows. Add a second way to see which does better.",
    );
  });
});
