import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { adaptSteps } from "../adaptSteps";
import { fitVerdict } from "../worldFit";
import { plural } from "./readyWorldText";
import type { AgentFit, AgentVersion } from "./readyWorld.types";

/** How far reading the agent's version and its fit has got. */
export interface FitReading {
  version: AgentVersion | null;
  versionLoading: boolean;
  versionsError: unknown;
  /** Why this version can't be used yet, or null. */
  notReady: string | null;
  fit: AgentFit | null;
  /** False while the fit shown counts another pairing than the one asked for. */
  counted: boolean;
  /** A just-connected code agent's tools are still being read. */
  reading: boolean;
  running: boolean;
  fitError: unknown;
  progress: Parameters<typeof adaptSteps>[0]["progress"];
}

type FitBlock =
  | { kind: "adapting" }
  | { kind: "text"; text: string }
  | { kind: "error"; message: string };

/** What stands between a picked agent and starting, or null. */
export function fitBlockOf({
  version,
  versionLoading,
  versionsError,
  notReady,
  fit,
  reading,
  fitError,
}: FitReading): FitBlock | null {
  if (versionLoading || (versionsError && !version)) {
    return { kind: "adapting" };
  }
  if (!version) {
    return { kind: "text", text: "This agent has no version to use yet" };
  }
  if (notReady) return { kind: "text", text: notReady };
  if (reading || !fit) return { kind: "adapting" };
  return fitError ? { kind: "error", message: errorMessage(fitError) } : null;
}

const versionStepOf = ({
  version,
  versionLoading,
  versionsError,
}: FitReading) => {
  if (versionsError && !version) {
    return {
      failed: `Couldn't read the agent's versions: ${errorMessage(versionsError)}`,
    };
  }
  return versionLoading ? "running" : "done";
};

/** Each step of adapting as it goes, and the one that failed and why. */
export function adaptStepsOf(state: FitReading) {
  const { version, reading, running, fitError, progress } = state;
  return adaptSteps({
    version: versionStepOf(state),
    progress: version ? progress : null,
    fitRunning: Boolean(version) && (running || reading),
    error: fitError && !reading ? errorMessage(fitError) : null,
  }).map((step) =>
    // Its code is still being read: not a failure yet.
    reading && step.key === "agent"
      ? {
          ...step,
          state: "running",
          detail: "Your agent's code is still being read",
        }
      : step,
  );
}

interface FitCheck {
  fit: AgentFit | null;
  counted: boolean;
  lockedBenchmark: boolean;
  /** An HTTP or OpenAI chat endpoint, which runs without its tools patched. */
  chatEndpoint: boolean;
}

/** What a counted fit allows, and what the Run button says about it. */
export function runRulesOf({
  fit,
  counted,
  lockedBenchmark,
  chatEndpoint,
}: FitCheck) {
  const verdict = fit && counted ? fitVerdict(fit) : null;
  // Such an agent has nothing to pair when the world requires tools.
  const noAgentTools =
    !lockedBenchmark &&
    !chatEndpoint &&
    counted &&
    Boolean(fit?.rows?.length) &&
    !fit?.agent_tools?.length;
  if (lockedBenchmark) {
    return {
      noAgentTools,
      cannotRun: false,
      runTip: "",
      runLabel: "Connect and run",
    };
  }
  return {
    noAgentTools,
    cannotRun: Boolean(verdict?.none || verdict?.requiresMappingReview),
    runTip: runTipOf(verdict, fit),
    runLabel:
      verdict?.verdict === "partial" && !verdict.requiresMappingReview
        ? `Run the ${plural(verdict.measurable, "measurable case")}`
        : "Run the same cases",
  };
}

function runTipOf(
  verdict: ReturnType<typeof fitVerdict> | null,
  fit: AgentFit | null,
) {
  if (!verdict || !fit) return "";
  if (verdict.requiresMappingReview) {
    return "Required tool inputs are missing. Adapt to review the mapping, or change the pairing or agent before running.";
  }
  if (verdict.none) {
    return "Nothing can be measured yet. Pair a world tool, or choose another world.";
  }
  // Fewer than half the cases measurable: Run stays the primary action and says how few count.
  return verdict.verdict === "partial" && verdict.measurable * 2 < fit.total
    ? `Only ${verdict.measurable} of ${plural(fit.total, "case")} can be measured.`
    : "";
}
