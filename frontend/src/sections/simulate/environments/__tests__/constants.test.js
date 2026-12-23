import { describe, it, expect } from "vitest";
import { DEFAULT_ENTRY_TAB } from "../environmentOptions";
import { CODE_UPLOAD_COPY } from "../codeUpload.constants";
import {
  DESIGN_MODALITY_LABELS,
  ENTRY_AGENT_TYPES,
  MODALITY,
} from "../agentTypes";
import { HOSTED_PLATFORMS_BY_TYPE } from "../hostedPlatforms";
import { REPO_PROVIDERS } from "../repoProviders";
import { ENV_STATUS, STATUS_META } from "../myEnvironments.constants";

const liveIds = (arr) => arr.filter((o) => !o.comingSoon).map((o) => o.id);
const comingSoonIds = (arr) => arr.filter((o) => o.comingSoon).map((o) => o.id);

describe("environmentOptions", () => {
  it("drops zip from the upload copy", () => {
    Object.values(CODE_UPLOAD_COPY).forEach((copy) => {
      expect(String(copy).toLowerCase()).not.toContain("zip");
    });
  });

  it("defaults the entry tab to My Environments", () => {
    expect(DEFAULT_ENTRY_TAB).toBe("my-environments");
  });
});

describe("agentTypes", () => {
  it("gates the agent-type roster", () => {
    expect(liveIds(ENTRY_AGENT_TYPES)).toEqual(["voice", "text", "browser", "computer"]);
    expect(comingSoonIds(ENTRY_AGENT_TYPES)).toEqual([
      "code",
      "robotics",
    ]);
  });

  it("offers Browser as its own entry and keeps Computer use", () => {
    const labels = ENTRY_AGENT_TYPES.map((t) => t.label);
    expect(labels).toContain("Browser");
    expect(labels).toContain("Computer use");
    expect(MODALITY.browser).toMatchObject({ id: "browser", label: "Browser" });
  });

  it("exposes shared human-readable labels for all synthetic modalities", () => {
    expect(MODALITY.ocr_document.label).toBe("OCR & Documents");
    expect(MODALITY.speech_asr.label).toBe("Speech & ASR");
    expect(MODALITY.multimodal_vqa.label).toBe("Multimodal & Charts");
    expect(MODALITY.procedural_sim.label).toBe("Procedural Sim");
    expect(DESIGN_MODALITY_LABELS).toMatchObject({
      chat: "Chat",
      voice: "Voice",
      ocr_document: "OCR & Documents",
      speech_asr: "Speech & ASR",
      multimodal_vqa: "Multimodal & Charts",
      procedural_sim: "Procedural Sim",
    });
  });
});

describe("repoProviders", () => {
  it("only github is live", () => {
    expect(liveIds(REPO_PROVIDERS)).toEqual(["github"]);
  });
});

describe("hostedPlatforms", () => {
  it("keeps only the voice and text rosters", () => {
    expect(Object.keys(HOSTED_PLATFORMS_BY_TYPE)).toEqual(["voice", "text", "browser", "computer"]);
    expect(HOSTED_PLATFORMS_BY_TYPE.voice.map((p) => p.id)).toEqual([
      "vapi",
      "retell",
      "other",
      "bland",
      "elevenlabs",
      "livekit",
    ]);
    expect(HOSTED_PLATFORMS_BY_TYPE.text.map((p) => p.id)).toEqual([
      "chat_endpoint",
      "retell_chat",
      "openai_assistants",
      "langgraph",
      "crewai",
      "claude_agents",
    ]);
  });
});

describe("STATUS_META", () => {
  it("has a pill for every environment status", () => {
    Object.values(ENV_STATUS).forEach((status) =>
      expect(STATUS_META[status]).toBeDefined(),
    );
  });
});
