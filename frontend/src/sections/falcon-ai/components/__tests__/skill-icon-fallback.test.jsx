import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import bundledIcons from "src/components/iconify/offline-icons.json";

import useFalconStore from "../../store/useFalconStore";
import { skillIcon } from "../../helpers/skillIcon";
import ChatInput from "../ChatInput";
import CustomizePanel from "../CustomizePanel";
import FalconAIHeader from "../FalconAIHeader";
import SkillPicker from "../SkillPicker";
import SlashCommandPicker from "../SlashCommandPicker";
import UserMessage from "../UserMessage";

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
  uploadFile: vi.fn(),
  checkStreamStatus: vi.fn(),
  fetchConversations: vi.fn(),
  getConversation: vi.fn(),
  falconAIQueryKeys: {
    connector: (id) => ["falcon-ai", "connector", id],
  },
}));

vi.mock("../../hooks/useFalconAPI", () => mocks);
vi.mock("../../hooks/useFalconContext", () => ({
  useFalconContext: () => ({ page: "general" }),
}));
vi.mock("../ContextSelector", () => ({ default: () => null }));

// Iconify is not mocked: these tests check what the app's own icon set draws.
const skillWith = (icon) => ({
  id: "skill-1",
  name: "Robot helper",
  slug: "robot-helper",
  description: "Helps with robots",
  instructions: "Help with robots.",
  is_builtin: false,
  is_active: true,
  trigger_phrases: [],
  tool_names: [],
  icon,
});

const saveSkill = (icon) => {
  const skill = skillWith(icon);
  useFalconStore.getState().setSkills([skill]);
  mocks.listSkills.mockResolvedValue({ results: [skill] });
  mocks.getSkill.mockResolvedValue({ result: skill });
};

const STAR = "solar:star-linear";
const BOLT = "solar:bolt-linear";

// How often the named icon is on screen, by the path it draws.
const drawn = (name) => {
  const [, d] = bundledIcons[name].body.match(/ d="([^"]+)"/);
  return document.querySelectorAll(`path[d="${d}"]`).length;
};

// Every place that draws a saved skill: its default icon, how often the skill
// is drawn there, and how to show it.
const PLACES = [
  ["the skill picker", STAR, 1, async () => render(<SkillPicker />)],
  [
    "the slash menu",
    BOLT,
    1,
    async () =>
      render(<SlashCommandPicker inputText="/robot" onSelect={vi.fn()} />),
  ],
  [
    "a sent message",
    BOLT,
    1,
    async () =>
      render(
        <UserMessage message={{ id: "m-1", content: "/robot-helper hello" }} />,
      ),
  ],
  [
    "the chat input",
    BOLT,
    1,
    async () => {
      render(<ChatInput onSend={vi.fn()} />);
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: "/robot-helper hello" },
      });
    },
  ],
  [
    "the chat header's Skills menu",
    STAR,
    1,
    async () => {
      render(<FalconAIHeader mode="fullpage" />);
      fireEvent.click(screen.getByTitle("Skills"));
    },
  ],
  [
    "the Customize list and detail",
    STAR,
    2,
    async () => {
      render(<CustomizePanel />);
      fireEvent.click(await screen.findByText("Robot helper"));
      await screen.findByText("Help with robots.");
    },
  ],
];

beforeEach(() => {
  vi.clearAllMocks();
  useFalconStore.getState().resetAll();
  mocks.fetchConnectors.mockResolvedValue({ results: [] });
});

describe("the icon of a saved skill", () => {
  it.each(PLACES)(
    "is the default in %s when the app does not ship it",
    async (_place, fallback, times, show) => {
      saveSkill("mdi:robot");
      await show();

      expect(document.querySelectorAll("[data-missing-icon]")).toHaveLength(0);
      expect(drawn(fallback)).toBe(times);
    },
  );

  it.each(PLACES)(
    "is its own in %s when the app ships it",
    async (_place, fallback, times, show) => {
      saveSkill("mdi:star");
      await show();

      expect(drawn("mdi:star")).toBe(times);
      expect(drawn(fallback)).toBe(0);
    },
  );
});

describe("skillIcon", () => {
  it.each([
    ["mdi:star", "mdi:star"],
    [" mdi:star ", "mdi:star"],
    ["mdi-star", "mdi:star"],
    ["mdi:robot", "solar:star-linear"],
    ["not an icon", "solar:star-linear"],
    ["", "solar:star-linear"],
    [null, "solar:star-linear"],
    [undefined, "solar:star-linear"],
  ])("draws %j as %s", (stored, drawn) => {
    expect(skillIcon(stored, "solar:star-linear")).toBe(drawn);
  });
});
