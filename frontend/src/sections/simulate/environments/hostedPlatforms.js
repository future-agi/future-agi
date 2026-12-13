import { AGENT_TYPES } from "src/sections/agents/constants";

// Hosted-platform providers grouped by agent type — the roster only makes sense
// once we know what kind of agent is being connected. Only the two live agent
// types (voice, chat) keep rosters; coming-soon types cannot be selected, so
// their rosters would be dead data. The five voice logos live in
// components/platformLogos.js — this module stays svg-free so it is runnable
// on its own.
export const HOSTED_PLATFORMS_BY_TYPE = {
  [AGENT_TYPES.VOICE]: [
    {
      id: "vapi",
      name: "Vapi",
      icon: "solar:phone-calling-rounded-linear",
      idLabel: "Assistant ID",
      idPlaceholder: "asst_9f2c…",
      keyLabel: "Vapi API key",
    },
    {
      id: "retell",
      name: "Retell AI",
      icon: "solar:microphone-3-linear",
      idLabel: "Agent ID",
      idPlaceholder: "agent_9f2c…",
      keyLabel: "Retell API key",
    },
    {
      // "Others" — an agent that already answers a phone number. The platform
      // dials it; the pasted system prompt only seeds scenarios. Backend
      // connector `phone`. Rendered with a Solar icon, not a brand logo.
      id: "other",
      name: "Others",
      isOther: true,
      icon: "solar:dialog-2-linear",
      idLabel: "Phone number",
      idPlaceholder: "+1 415 555 1234",
      keyLabel: "API key",
    },
    {
      id: "bland",
      name: "Bland.ai",
      icon: "solar:phone-linear",
      idLabel: "Pathway ID",
      idPlaceholder: "pathway_9f2c…",
      keyLabel: "Bland API key",
      // Not a real connector yet (submit would 400) — surfaced but not selectable.
      comingSoon: true,
    },
    {
      id: "elevenlabs",
      name: "ElevenLabs",
      icon: "solar:soundwave-linear",
      idLabel: "Agent ID",
      idPlaceholder: "agent_9f2c…",
      keyLabel: "ElevenLabs API key",
      // Not a real connector yet (submit would 400) — surfaced but not selectable.
      comingSoon: true,
    },
    {
      id: "livekit",
      name: "LiveKit",
      icon: "solar:server-minimalistic-linear",
      isLiveKit: true,
      idLabel: "Agent name",
      idPlaceholder: "returns-line-agent",
      idHelper:
        "Enter it exactly as it appears in your LiveKit dashboard, including case.",
      keyLabel: "LiveKit API key",
      keyPlaceholder: "APIxxxxxxxxxxxx",
    },
  ],
  [AGENT_TYPES.CHAT]: [
    {
      id: "chat_endpoint",
      name: "Chat endpoint (HTTP / OpenAI-compatible)",
      isChatEndpoint: true,
      icon: "solar:chat-round-dots-linear",
      idLabel: "Endpoint URL",
      idPlaceholder: "https://api.example.com/v1/chat/completions",
      keyLabel: "API key (optional)",
    },
    {
      id: "retell_chat",
      name: "Retell AI",
      icon: "solar:chat-round-line-linear",
      idLabel: "Chat agent ID",
      idPlaceholder: "agent_9f2c…",
      keyLabel: "Retell API key",
    },
    {
      id: "openai_assistants",
      name: "OpenAI Assistants",
      icon: "solar:magic-stick-3-linear",
      idLabel: "Assistant ID",
      idPlaceholder: "asst_9f2c…",
      keyLabel: "OpenAI API key",
      comingSoon: true,
    },
    {
      id: "langgraph",
      name: "LangGraph Cloud",
      icon: "solar:diagram-up-linear",
      idLabel: "Deployment URL",
      idPlaceholder: "https://…",
      keyLabel: "LangSmith API key",
      comingSoon: true,
    },
    {
      id: "crewai",
      name: "CrewAI",
      icon: "solar:users-group-rounded-linear",
      idLabel: "Crew ID",
      idPlaceholder: "crew_9f2c…",
      keyLabel: "CrewAI API key",
      comingSoon: true,
    },
    {
      id: "claude_agents",
      name: "Claude Agents",
      icon: "solar:atom-linear",
      idLabel: "Agent name",
      idPlaceholder: "support-agent",
      keyLabel: "Anthropic API key",
      comingSoon: true,
    },
  ],
  browser: [
    {
      id: "browserbase",
      name: "Browserbase",
      icon: "solar:global-linear",
      idLabel: "Project ID",
      idPlaceholder: "proj_9f2c…",
      keyLabel: "Browserbase API key",
      comingSoon: true,
    },
    {
      id: "browser_use_cloud",
      name: "Browser Use Cloud",
      icon: "solar:cursor-linear",
      idLabel: "Agent ID",
      idPlaceholder: "bu_9f2c…",
      keyLabel: "Browser Use API key",
      comingSoon: true,
    },
  ],
  computer: [
    {
      id: "anthropic_cua",
      name: "Claude Computer Use",
      icon: "solar:monitor-linear",
      idLabel: "Agent ID",
      idPlaceholder: "cua_9f2c…",
      keyLabel: "Anthropic API key",
      comingSoon: true,
    },
    {
      id: "openai_cua",
      name: "OpenAI Computer Use",
      icon: "solar:laptop-linear",
      idLabel: "Assistant ID",
      idPlaceholder: "asst_9f2c…",
      keyLabel: "OpenAI API key",
      comingSoon: true,
    },
  ],
};

export const HOSTED_EMPTY_ROSTER_COPY =
  "No hosted platforms for this agent type yet. Try Source repository instead.";
