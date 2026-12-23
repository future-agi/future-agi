import { AGENT_TYPES } from "src/sections/agents/constants";

// The agent-type picker on the Hosted-platform panel. Voice and Chat are live;
// the remaining modalities are gated until their rosters ship.
export const ENTRY_AGENT_TYPES = [
  {
    id: AGENT_TYPES.VOICE,
    label: "Voice",
    icon: "solar:phone-calling-rounded-linear",
  },
  { id: AGENT_TYPES.CHAT, label: "Chat", icon: "solar:chat-round-linear" },
  {
    id: "browser",
    label: "Browser",
    icon: "solar:global-linear",
  },
  {
    id: "computer",
    label: "Computer use",
    icon: "solar:monitor-linear",
  },
  {
    id: "code",
    label: "Code",
    icon: "solar:code-square-linear",
    comingSoon: true,
  },
  {
    id: "robotics",
    label: "Robotics",
    icon: "solar:cpu-bolt-linear",
    comingSoon: true,
  },
];

// Modality metadata for the My Environments agent-type cell. Keyed by the same
// ids the flattened rows carry (chat === AGENT_TYPES.CHAT === "text").
export const MODALITY = {
  [AGENT_TYPES.VOICE]: {
    id: AGENT_TYPES.VOICE,
    label: "Voice",
    icon: "solar:microphone-3-linear",
  },
  [AGENT_TYPES.CHAT]: {
    id: AGENT_TYPES.CHAT,
    label: "Chat",
    icon: "solar:chat-round-line-linear",
  },
  browser: {
    id: "browser",
    label: "Browser",
    icon: "solar:global-linear",
  },
  computer: {
    id: "computer",
    label: "Computer use",
    icon: "solar:monitor-linear",
  },
  code: { id: "code", label: "Code", icon: "solar:code-square-linear" },
  robotics: {
    id: "robotics",
    label: "Robotics",
    icon: "solar:bicycling-linear",
  },
  world: { id: "world", label: "Games & worlds", icon: "solar:gamepad-linear" },
  tools: {
    id: "tools",
    label: "Tools & protocols",
    icon: "solar:widget-6-linear",
  },
  ocr_document: {
    id: "ocr_document",
    label: "OCR & Documents",
    icon: "solar:document-text-linear",
  },
  speech_asr: {
    id: "speech_asr",
    label: "Speech & ASR",
    icon: "solar:soundwave-linear",
  },
  multimodal_vqa: {
    id: "multimodal_vqa",
    label: "Multimodal & Charts",
    icon: "solar:chart-square-linear",
  },
  procedural_sim: {
    id: "procedural_sim",
    label: "Procedural Sim",
    icon: "solar:cpu-bolt-linear",
  },
};

// Design modalities shared across DesignForm, DesignWorkspace, and SourceReviewDesign.
// Keys match backend `HarnessDesignRequestSerializer.modality` choices.
export const DESIGN_MODALITIES = [
  { value: "chat", label: "Chat" },
  { value: "voice", label: "Voice" },
  { value: "ocr_document", label: MODALITY.ocr_document.label },
  { value: "speech_asr", label: MODALITY.speech_asr.label },
  { value: "multimodal_vqa", label: MODALITY.multimodal_vqa.label },
  { value: "procedural_sim", label: MODALITY.procedural_sim.label },
];

export const SPECIALIZED_DESIGN_MODALITIES = DESIGN_MODALITIES.filter(
  (item) => item.value !== "chat" && item.value !== "voice",
);

export const DESIGN_MODALITY_LABELS = Object.fromEntries(
  DESIGN_MODALITIES.map((item) => [item.value, item.label]),
);

// Shown when a row's agent type is missing or unrecognised. We deliberately do
// NOT fall back to Chat — an unknown modality is not a chat agent, and labelling
// it "Chat" misreports repo/upload/other envs whose type the backend hasn't set.
export const UNIDENTIFIED_MODALITY = {
  id: "unidentified",
  label: "Not identified",
  icon: "solar:question-circle-linear",
};

export const CALL_DIRECTION = { INBOUND: "inbound", OUTBOUND: "outbound" };

export const CALL_DIRECTION_LABEL = {
  [CALL_DIRECTION.INBOUND]: "Inbound: we call your agent",
  [CALL_DIRECTION.OUTBOUND]: "Outbound: your agent dials us",
};
