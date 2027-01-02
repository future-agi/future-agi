export const DEFAULT_CODING_AGENT_IMAGE = "omega/coding-agent:latest";

const SAFE_IMAGE_REF_RE =
  /^[a-z0-9][a-z0-9._/-]{1,190}(?::[a-zA-Z0-9._-]{1,64}|@sha256:[a-f0-9]{64})?$/;

export const CODING_AGENT_TEMPLATE_META = {
  id: "coding-agent",
  name: "Coding Agent",
  summary:
    "Autonomous coding agent environment with Node 22, Python 3.12, git & ripgrep",
  contents: [
    "Node.js 22 LTS & Python 3.12 + uv/pytest",
    "Git, ripgrep, fd & tmux",
    "Ready for headless coding-agent workflows",
  ],
  sizeHint: "medium",
};

const BASE_TEMPLATE_META = {
  "omega/python-3.12:latest": {
    id: "python-3.12",
    name: "Python 3.12 Data/ML",
    summary: "Python 3.12, pip, numpy, pandas & pytest preinstalled",
    contents: [
      "Python 3.12.3 + pip & uv",
      "NumPy, Pandas, Pytest & HTTPX",
      "Git & standard Linux shell utilities",
    ],
    sizeHint: "medium",
  },
  "omega/node-22:latest": {
    id: "node-22",
    name: "Node 22 + TypeScript",
    summary: "Node 22 LTS, npm, pnpm, tsx & Vitest ready",
    contents: [
      "Node.js 22 LTS + npm & pnpm",
      "TypeScript, tsx & Vitest",
      "Git, curl & jq",
    ],
    sizeHint: "medium",
  },
  "omega/ubuntu-24-docker:latest": {
    id: "ubuntu-24-docker",
    name: "Ubuntu 24 + Docker",
    summary: "Ubuntu 24.04 LTS with bash, curl, build-essential & Docker CLI",
    contents: [
      "Ubuntu 24.04 LTS base",
      "Docker CLI & build-essential",
      "bash, curl, jq & git",
    ],
    sizeHint: "large",
  },
  "omega/cuda-12-a10g:latest": {
    id: "cuda-a10g",
    name: "CUDA A10G GPU · $0.95/hr",
    summary: "NVIDIA A10G 24 GB VRAM, CUDA 12.4, PyTorch & vLLM",
    contents: [
      "NVIDIA A10G (24 GiB VRAM) + CUDA 12.4",
      "PyTorch, Transformers & vLLM",
      "Python 3.12 + nvidia-smi",
    ],
    sizeHint: "xl",
  },
};

// The image a page's own config names, then the one the server was started with
// (docker-entrypoint.sh), then the build's.
export function resolveCodingAgentImage(
  env = import.meta.env,
  runtimeConfig = globalThis.__OMEGA_SANDBOX_CONFIG__,
) {
  const candidates = [
    runtimeConfig?.codingAgentImage,
    globalThis.__FUTURE_AGI_CONFIG__?.VITE_OMEGA_CODING_AGENT_IMAGE,
    env?.VITE_OMEGA_CODING_AGENT_IMAGE,
  ];
  for (const raw of candidates) {
    if (typeof raw === "string") {
      const trimmed = raw.trim();
      if (trimmed && SAFE_IMAGE_REF_RE.test(trimmed)) {
        return trimmed;
      }
    }
  }
  return DEFAULT_CODING_AGENT_IMAGE;
}

export function getTemplateCatalogMeta(
  env = import.meta.env,
  runtimeConfig = globalThis.__OMEGA_SANDBOX_CONFIG__,
) {
  const codingAgentImage = resolveCodingAgentImage(env, runtimeConfig);
  return {
    ...BASE_TEMPLATE_META,
    [codingAgentImage]: CODING_AGENT_TEMPLATE_META,
  };
}
