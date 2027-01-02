import {
  OmegaFinalResponseRequiredError,
  OmegaRuntime,
  ProviderRegistry,
  ToolRegistry,
} from "@future-agi/omega-core";
import { ProtocolError } from "./frame.mjs";

/*
 * Omega chooses the next step. The host keeps the transcript, the tools and every rule,
 * so all of Omega's own additions are off: each would be a request the host did not ask
 * for, or a change of what the model reads.
 */
const RUNTIME_OPTIONS = {
  autoTracing: false,
  contextCapture: "off",
  journal: false,
  preFinishCheck: false,
  modelRetry: false,
  redactToolResultSecrets: false,
  screenUntrustedToolResults: false,
  memoryMaintenance: false,
  toolConcurrency: 64,
};

const RUN_OPTIONS = {
  budgetWarning: false,
  preFinishCheck: false,
  actionFollowThrough: false,
  strictToolAllowlist: true,
  rawStringToolResults: true,
};

const AGENT = {
  id: "host",
  name: "host",
  instructions: "host",
  model: "host",
  tools: ["host_tool"],
  skills: [],
  learning: { mode: "off" },
};

// Far above what a host uses. A number without a limit could use up the memory that all
// runs of this process share.
const MOST_TURNS = 1000;
const MOST_TOOL_CALLS = 1000;

const isFlag = (value) => typeof value === "boolean";
const isNumber = (value, least, most) =>
  Number.isInteger(value) && value >= least && value <= most;

export async function runRequest(conn, start) {
  if (
    !isNumber(start.max_turns, 1, MOST_TURNS) ||
    !isNumber(start.max_repairs, 0, 1) ||
    !isFlag(start.second_look)
  ) {
    throw new ProtocolError("bad_frame");
  }

  let calls = 0; // model calls asked for
  let last; // the newest reply that is not a check
  let step; // the one step.call of that reply
  let finish = false; // the host has said that the next model call must be the last
  let checked = false;
  let fault;

  // Omega turns an error inside a tool into a tool result and goes on. So the first wrong
  // answer of the host is kept, and nothing more is asked after it.
  async function ask(question, type, fits) {
    if (fault) throw fault;
    conn.send(question);
    const answer = await conn.receive();
    if (
      answer.type !== type ||
      answer.call !== question.call ||
      !fits(answer)
    ) {
      fault = new ProtocolError("bad_frame");
      throw fault;
    }
    return answer;
  }

  function askModel(purpose) {
    calls += 1;
    return ask(
      { type: "model.call", call: calls, purpose },
      "model.result",
      (reply) =>
        isNumber(
          reply.tool_calls,
          0,
          purpose === "answer" ? MOST_TOOL_CALLS : 0,
        ) &&
        isFlag(reply.empty) &&
        (reply.valid === undefined || isFlag(reply.valid)) &&
        (purpose !== "check" || isFlag(reply.refuted)),
    );
  }

  const provider = {
    id: "host",
    supports: ["text"],
    honorsMaxOutputTokens: true,
    async generate(request) {
      last = await askModel(request.toolChoice === "none" ? "final" : "answer");
      step = undefined;
      return {
        content: last.tool_calls || last.empty ? "" : `answer ${last.call}`,
        // No two calls look alike, or Omega would add its hints about repetition.
        toolCalls: Array.from({ length: last.tool_calls }, (_, index) => {
          const id = `c${last.call}_${index}`;
          return { id, name: "host_tool", arguments: { id } };
        }),
        usage: { inputTokens: 1, outputTokens: 1, totalTokens: 2 },
      };
    },
  };

  const tool = {
    name: "host_tool",
    description: "host",
    inputSchema: { type: "object", additionalProperties: true },
    annotations: { readOnly: true, approval: { mode: "never" } },
    async execute(_input, { toolCallId }) {
      // The host runs all tool calls of a reply together: the first one asks for it.
      step ??= ask(
        { type: "step.call", call: last.call },
        "step.result",
        (result) => isFlag(result.finish),
      );
      if ((await step).finish) finish = true;
      return `result ${toolCallId}`;
    },
  };

  const verifier = {
    async verify() {
      let refuted = false;
      // One check per run. An invalid answer goes to repair instead.
      if (!checked && last.valid !== false) {
        checked = true;
        refuted = (await askModel("check")).refuted;
      }
      return {
        protocol: "omega-adversarial-verify/v0",
        verdict: refuted ? "likely_wrong" : "likely_correct",
        accept: !refuted,
        ...(refuted ? { refutation: "see the host" } : {}),
      };
    },
  };

  const runtime = new OmegaRuntime({
    ...RUNTIME_OPTIONS,
    maxTurns: start.max_turns,
    ...(start.second_look
      ? {
          adversarialVerify: {
            verifier,
            maxRetries: 1,
            exhaustion: "deliver_refuted",
          },
        }
      : {}),
    providers: new ProviderRegistry().register(provider),
    tools: new ToolRegistry({ validateInput: false }).register(tool),
  });

  let stop;
  try {
    const result = await runtime.run(
      AGENT,
      { input: "host", signal: conn.signal },
      {
        ...RUN_OPTIONS,
        skipAdversarialVerify: !start.second_look,
        onToolResult: () => (finish ? { action: "finalize" } : undefined),
      },
    );
    stop = result.stopReason === "turn_limit" ? "turn_limit" : "answer";
  } catch (error) {
    if (!(error instanceof OmegaFinalResponseRequiredError)) {
      throw fault ?? error;
    }
    stop = "empty";
  }
  if (stop !== "empty" && last.valid === false && start.max_repairs === 1) {
    await askModel("repair");
  }
  if (fault) throw fault;
  conn.send({ type: "run.done", stop, model_calls: calls });
}
