// The shared Omega layer with a ready session: the harness answers every sandbox
// read itself through SandboxesApiProvider, so nothing reaches a gateway.
export * from "/src/sections/omega/shared/index.js";

const session = {
  state: "ready",
  code: null,
  message: null,
  recheck: () => {},
};

export const useOmegaSession = () => session;
