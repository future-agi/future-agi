import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, fireEvent } from "src/utils/test-utils";

import SkillEditorDialog from "../SkillEditorDialog";
import CustomizePanel from "../CustomizePanel";

// The left menu, the page title and the Customize copy call this product
// "Chat" ("Teach Chat your processes...", "Connect Chat to your data and
// tools."), so the skill Instructions field names it the same way in both
// skill editors, for a new skill and when editing one.
const mocks = vi.hoisted(() => ({
  listSkills: vi.fn(),
  getSkill: vi.fn(),
  createSkill: vi.fn(),
  updateSkill: vi.fn(),
  deleteSkill: vi.fn(),
  fetchConnectors: vi.fn(),
  getConnector: vi.fn(),
  deleteConnector: vi.fn(),
  updateConnectorTools: vi.fn(),
  discoverConnectorTools: vi.fn(),
  authenticateConnector: vi.fn(),
  falconAIQueryKeys: {
    connector: (id) => ["falcon-ai", "connector", id],
  },
}));

vi.mock("../../hooks/useFalconAPI", () => mocks);

const INSTRUCTIONS =
  "Write detailed instructions for how Chat should behave when this skill is active...";

const SKILL = {
  id: "skill-1",
  name: "Bug triage",
  description: "",
  icon: "mdi:bug-outline",
  instructions: "Group new errors by their likely cause.",
  trigger_phrases: ["triage errors"],
};

const renderCustomize = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <CustomizePanel />
    </QueryClientProvider>,
  );
};

const expectChatPlaceholder = () => {
  // The Customize field has no accessible label, so find it by the part of
  // the placeholder that does not carry the name.
  const field = screen.getByPlaceholderText(
    /should behave when this skill is active/,
  );
  expect(field).toHaveAttribute("placeholder", INSTRUCTIONS);
  expect(screen.queryByPlaceholderText(/Falcon/)).toBeNull();
};

beforeEach(() => {
  vi.clearAllMocks();
  mocks.listSkills.mockResolvedValue({ results: [] });
  mocks.fetchConnectors.mockResolvedValue({ results: [] });
});

describe("skill Instructions placeholder names Chat", () => {
  it("Create Skill window", () => {
    render(
      <SkillEditorDialog
        open
        skill={null}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    expectChatPlaceholder();
  });

  it("Edit Skill window", () => {
    render(
      <SkillEditorDialog
        open
        skill={SKILL}
        onClose={vi.fn()}
        onSaved={vi.fn()}
      />,
    );

    expectChatPlaceholder();
  });

  it("Customize: new skill", async () => {
    renderCustomize();
    await screen.findByText("No skills yet");
    fireEvent.click(screen.getByTitle("Create skill"));

    expectChatPlaceholder();
  });

  it("Customize: editing a skill", async () => {
    const { instructions: _omit, ...listRow } = SKILL;
    mocks.listSkills.mockResolvedValue({ results: [listRow] });
    mocks.getSkill.mockResolvedValue({ result: SKILL });
    renderCustomize();

    fireEvent.click(await screen.findByText(SKILL.name));
    await screen.findByText(SKILL.instructions);
    fireEvent.click(screen.getByText("Edit skill"));

    expectChatPlaceholder();
  });
});
