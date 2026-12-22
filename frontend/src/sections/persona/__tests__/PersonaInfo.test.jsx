import React from "react";
import { describe, expect, it, vi } from "vitest";
import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import PersonaInfo from "../PersonaInfo/PersonaInfo";
import PersonaInfoDrawer from "../PersonaInfo/PersonaInfoDrawer";

const VOICE_PERSONA = {
  id: "persona-mara",
  name: "Mara — legalistic small-biz owner",
  description: "Cites contract sections that do not exist.",
  simulationType: "voice",
  isDefault: false,
  gender: ["female"],
  ageGroup: ["40-50"],
  location: ["United States"],
  occupation: ["Business Owner"],
  languages: ["en"],
  personality: ["Detail-oriented"],
  communicationStyle: ["Assertive"],
  accent: ["american"],
  multilingual: false,
  conversationSpeed: ["1.0"],
  backgroundSound: false,
  finishedSpeakingSensitivity: [5],
  interruptSensitivity: [3],
};

const CHAT_PERSONA = {
  id: "persona-valencia",
  name: "V08 Valencia",
  description: "Spanish banking customer",
  simulationType: "text",
  isDefault: true,
  gender: ["female"],
  languages: ["chinese", "bengali"],
  personality: ["Friendly and cooperative"],
  communicationStyle: [],
  accent: ["american"],
  tone: "formal",
  verbosity: "brief",
  slangUsage: "light",
  emojiUsage: "",
  regionalMix: null,
};

// The key-value rows of one panel, as [label, value] pairs.
const panelRows = (testId) => {
  const panel = screen.getByTestId(testId);
  const terms = within(panel).queryAllByRole("term");
  const defs = within(panel).queryAllByRole("definition");
  return terms.map((term, index) => [
    term.textContent,
    defs[index]?.textContent,
  ]);
};

describe("Persona info drawer", () => {
  it("labels the profession instead of showing a bare suitcase icon", () => {
    render(<PersonaInfo persona={VOICE_PERSONA} />);

    expect(panelRows("persona-info-basic")).toEqual([
      ["Gender", "Female"],
      ["Age", "40-50"],
      ["Location", "United States"],
      ["Profession", "Business Owner"],
      ["Languages", "en"],
    ]);
  });

  it("drops empty basic info rows, including an empty profession", () => {
    render(
      <PersonaInfo
        persona={{
          ...VOICE_PERSONA,
          ageGroup: [],
          occupation: [],
          location: [""],
        }}
      />,
    );

    const labels = panelRows("persona-info-basic").map(([label]) => label);
    expect(labels).toEqual(["Gender", "Languages"]);
    expect(screen.queryByText("Profession")).not.toBeInTheDocument();
  });

  it("shows voice settings as sentence-case label/value rows, not chips", () => {
    render(<PersonaInfo persona={VOICE_PERSONA} />);

    expect(panelRows("persona-info-behaviour")).toEqual([
      ["Personality", "Detail-oriented"],
      ["Communication style", "Assertive"],
      ["Accent", "American"],
    ]);
    expect(panelRows("persona-info-conversation")).toEqual([
      ["Multilingual", "Off"],
      ["Conversation speed", "1.0"],
      ["Background noise", "No"],
      ["Finished speaking sensitivity", "5"],
      ["Interrupt sensitivity", "3"],
    ]);
    // The old chip text ("Multilinguality: OFF") is gone.
    expect(screen.queryByText(/Multilinguality/)).not.toBeInTheDocument();
    expect(screen.queryByText("OFF")).not.toBeInTheDocument();
    expect(screen.queryByTestId("persona-info-chat")).not.toBeInTheDocument();
  });

  it("shows chat settings with readable labels and no accent", () => {
    render(<PersonaInfo persona={CHAT_PERSONA} />);

    expect(panelRows("persona-info-basic")).toEqual([
      ["Gender", "Female"],
      ["Languages", "Chinese, Bengali"],
    ]);
    expect(panelRows("persona-info-behaviour")).toEqual([
      ["Personality", "Friendly and cooperative"],
    ]);
    expect(panelRows("persona-info-chat")).toEqual([
      ["Tone", "Formal"],
      ["Verbosity", "Brief"],
      ["Slang level", "Light"],
    ]);
    expect(
      screen.queryByTestId("persona-info-conversation"),
    ).not.toBeInTheDocument();
    // Raw field names never leak into the UI.
    expect(screen.queryByText(/slangUsage/)).not.toBeInTheDocument();
  });

  it("keeps an empty settings panel to one short line", () => {
    render(
      <PersonaInfo
        persona={{
          ...VOICE_PERSONA,
          personality: [],
          communicationStyle: [],
          accent: [],
        }}
      />,
    );

    const panel = screen.getByTestId("persona-info-behaviour");
    expect(within(panel).getByText("Behavioural settings")).toBeVisible();
    expect(within(panel).getByText("None added")).toBeVisible();
    expect(
      screen.queryByText(/You have not added any behavioural settings yet/),
    ).not.toBeInTheDocument();
  });

  it("uses sentence-case titles and adds no header subtitle", () => {
    render(<PersonaInfo persona={VOICE_PERSONA} />);

    expect(
      screen.getByRole("heading", { name: "Persona info" }),
    ).toBeInTheDocument();
    for (const title of [
      "Basic info",
      "Behavioural settings",
      "Conversation settings",
    ]) {
      expect(screen.getByText(title)).toBeInTheDocument();
    }
    expect(screen.queryByText("Persona Info")).not.toBeInTheDocument();
  });

  it("renders the footer button as the filled primary action", async () => {
    const onUse = vi.fn();
    const user = userEvent.setup();
    render(
      <PersonaInfo persona={VOICE_PERSONA} onUseInEnvironment={onUse} />,
    );

    const button = screen.getByRole("button", { name: "Use in environment" });
    expect(button.className).toMatch(/MuiButton-contained/);
    expect(button.className).toMatch(/MuiButton-containedPrimary/);
    await user.click(button);
    expect(onUse).toHaveBeenCalledWith(VOICE_PERSONA);
  });

  it("hides the footer button when the persona is not saved", () => {
    render(
      <PersonaInfo
        persona={{ ...VOICE_PERSONA, id: undefined }}
        onUseInEnvironment={vi.fn()}
      />,
    );

    expect(
      screen.queryByRole("button", { name: "Use in environment" }),
    ).not.toBeInTheDocument();
  });

  it("closes from the cross in the drawer header", async () => {
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <PersonaInfoDrawer open onClose={onClose} persona={CHAT_PERSONA} />,
    );

    await user.click(screen.getByRole("button", { name: "Close" }));
    expect(onClose).toHaveBeenCalled();
  });

  it("uses the environment drawer: page stays visible, one close cross", () => {
    render(<PersonaInfoDrawer open onClose={vi.fn()} persona={CHAT_PERSONA} />);

    const backdrop = document.querySelector(".MuiBackdrop-root");
    expect(backdrop).not.toBeNull();
    expect(backdrop.style.backgroundColor).toBe("transparent");
    expect(screen.getAllByRole("button", { name: "Close" })).toHaveLength(1);
  });
});
