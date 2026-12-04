/*
  Which client or library to use for what (plan clients.md "The intended
  boundaries" and "SDK boundaries: what goes where"; T49, T39).

  Rule (plan): anything that touches the Future AGI platform belongs in the
  Future AGI SDK. traceAI and ALK stay as they are; either can send data to
  Future AGI when configured without becoming a platform client.
*/

/** One row per client: what it is for, where it runs, and what it is not. */
export const CLIENTS = [
  {
    id: "sdk",
    name: "futureagi SDK",
    install: "pip install futureagi",
    useFor:
      "Anything that touches the platform from code: environments, runs, Epochs, RL sessions",
    runs: "Your code calls Future AGI; the work runs in our cloud",
    notFor: "Evals library or tracer",
  },
  {
    id: "fi",
    name: "fi CLI",
    install: "brew install future-agi/tap/fi",
    useFor: "The same platform jobs from a terminal, CI or a coding agent",
    runs: "Calls the platform API directly",
    notFor: "Running simulations on your machine",
  },
  {
    id: "traceai",
    name: "traceAI",
    install: "pip install traceai-<framework>",
    useFor: "Tracing your agent; sends traces to Observe when configured",
    runs: "Inside your agent",
    notFor: "Platform jobs; not replaced by fi or the SDK",
  },
  {
    id: "alk",
    name: "ALK (open source)",
    install: "pip install agent-learning-kit",
    useFor: "Defining evals and running simulations on your machine",
    runs: "Your machine; sends results to Future AGI only once connected",
    notFor: "A platform client; cloud parity isn't promised",
  },
  {
    id: "gateway",
    name: "Gateway SDKs",
    install: "Your provider's SDK, pointed at the gateway",
    useFor: "Sending model requests through the Future AGI gateway",
    runs: "Inside your agent",
    notFor: "Platform jobs",
  },
];

/**
 * Where ALK meets the platform today, and where each part should live
 * (T49: "List every ALK function that touches the platform today and where it
 * should live"). ALK's own APIs stay unchanged.
 */
export const ALK_PLATFORM_MAP = [
  {
    id: "connect",
    fn: "agent-learn connect",
    does: "Links ALK to a workspace with an API key",
    lives: "ALK command; the call it makes goes through the futureagi SDK",
  },
  {
    id: "results",
    fn: "Sending results and traces",
    does: "Uploads the runs you choose after connecting",
    lives: "futureagi SDK",
  },
  {
    id: "telemetry",
    fn: "Telemetry",
    does: "Usage counts, off until connected",
    lives: "Stays in ALK",
  },
  {
    id: "update",
    fn: "Update check",
    does: "Checks for a newer ALK version",
    lives: "Stays in ALK; not a platform call",
  },
  {
    id: "model",
    fn: "Model provider calls",
    does: "The harness's model steps, with your own key",
    lives: "Stays in ALK; never through Future AGI",
  },
];

/**
 * Deprecations (T39): each ships a migration guide, compatibility tests and
 * advance notice. traceAI and ALK are out of scope; they stay as they are.
 * `state`: notice (announced, both work) · removed.
 */
export const DEPRECATIONS = [
  {
    id: "py-hand-written",
    from: "futureagi ≤ 0.x hand-written platform client",
    to: "futureagi SDK (generated from the API contract)",
    noticeOn: "Announced 1 Dec 2026",
    removedOn: "Removed no earlier than 1 Mar 2027",
    tests: { passed: 46, total: 48 },
    state: "notice",
    steps: [
      {
        title: "Upgrade the package",
        code: "pip install --upgrade futureagi",
      },
      {
        title: "Swap the client",
        before: "from fi.client import Client\nclient = Client(api_key=KEY)",
        after:
          "from futureagi import FutureAGI\nclient = FutureAGI(api_key=KEY)",
      },
      {
        title: "Rename the calls you use",
        before: "client.run_simulation(env_id, agent_id)",
        after: "client.runs.create(environment_id=env_id, agent_id=agent_id)",
      },
    ],
    untested: [
      "Streaming run events: wait on client.runs.get(...) instead",
      "Custom HTTP transports",
    ],
  },
];
