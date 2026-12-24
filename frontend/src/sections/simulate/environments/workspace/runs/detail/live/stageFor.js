import { createElement, isValidElement } from "react";
import PropTypes from "prop-types";

import {
  CONNECTOR_STAGE_MAP,
  FALLBACK_STAGE_TYPE,
  LIVE_STAGE_TYPE,
  STAGE_REGISTRY_COPY,
} from "./stageRegistry.constants";

/**
 * @typedef {import("src/generated/api-contracts/api.schemas").LiveRunAgentApi} LiveRunAgentApi
 * @typedef {import("src/generated/api-contracts/api.schemas").LiveRunSummaryApi} LiveRunSummaryApi
 * @typedef {import("src/generated/api-contracts/api.schemas").LiveTrialRowApi} LiveTrialRowApi
 * @typedef {import("src/generated/api-contracts/api.schemas").LiveTrialEvidenceResponseApi} LiveTrialEvidenceResponseApi
 */

/**
 * Shared props contract for every registered live stage component (`CallPlayer`,
 * `ThreadView`, `ToolLog`, and future stage views).
 *
 * Extension point for future stages (e.g. `browser` or `terminal`):
 * 1. Implement a React component accepting `LiveStageProps`.
 * 2. Register it via `registerStage("browser", BrowserStage)` (or `"terminal"`).
 * 3. Once the backend emits matching `run.agent.type_stage` values, `stageFor`
 *    resolves to the new component without changing `RunDetail` or this file.
 *
 * @typedef {object} LiveStageProps
 * @property {LiveRunSummaryApi | null} [run]
 * @property {LiveTrialRowApi | null} [trial]
 * @property {LiveTrialEvidenceResponseApi | null} [evidence]
 * @property {boolean} [isLive]
 * @property {boolean} [isLoading]
 * @property {boolean} [isFetching]
 * @property {boolean} [isEvidenceError]
 * @property {(() => void) | null} [onRetryEvidence]
 * @property {string | null} [serverNow]
 * @property {boolean} [isFallback]
 * @property {string | null} [fallbackNote]
 */

/**
 * Shared props contract for the multi-agent participant lanes wrapper.
 * Register a wrapper via `registerParticipantsWrapper(Component)` to wrap any
 * resolved stage when `run.agent.multi_agent` is true.
 *
 * @typedef {object} LiveParticipantsWrapperProps
 * @property {LiveRunSummaryApi | null} [run]
 * @property {LiveTrialRowApi | null} [trial]
 * @property {LiveTrialEvidenceResponseApi | null} [evidence]
 * @property {boolean} [isLive]
 * @property {string} [stageType]
 * @property {import("react").ReactNode} [children]
 */

/**
 * @typedef {object} ResolvedLiveStage
 * @property {string} stageType
 * @property {import("react").ComponentType<LiveStageProps>} Component
 * @property {import("react").ComponentType<LiveParticipantsWrapperProps> | null} ParticipantsWrapper
 * @property {boolean} wrapWithParticipants
 * @property {boolean} isFallback
 * @property {string | null} fallbackNote
 */

function isValidStageComponent(component) {
  if (typeof component === "function") return true;
  return (
    typeof component === "object" &&
    component !== null &&
    "$$typeof" in component &&
    !isValidElement(component)
  );
}

function normalizeIdentifier(value) {
  if (typeof value !== "string") return "";
  return value.trim();
}

function createStageSlot(stageType) {
  const stageLabel = STAGE_REGISTRY_COPY.stageLabel[stageType] ?? stageType;

  function LiveStageSlot({ fallbackNote = null }) {
    return createElement(
      "div",
      {
        "data-testid": `live-stage-slot-${stageType}`,
        "data-stage-type": stageType,
        "data-stage-placeholder": "true",
      },
      fallbackNote || STAGE_REGISTRY_COPY.stagePendingNotice(stageLabel),
    );
  }

  LiveStageSlot.displayName = `LiveStageSlot(${stageType})`;
  LiveStageSlot.propTypes = {
    fallbackNote: PropTypes.string,
  };
  return LiveStageSlot;
}

function DefaultParticipantsSlot({ children = null }) {
  return children;
}

DefaultParticipantsSlot.displayName = "LiveParticipantsSlot";
DefaultParticipantsSlot.propTypes = {
  children: PropTypes.node,
};

const DEFAULT_STAGES = Object.freeze({
  [LIVE_STAGE_TYPE.CALL]: createStageSlot(LIVE_STAGE_TYPE.CALL),
  [LIVE_STAGE_TYPE.CHAT]: createStageSlot(LIVE_STAGE_TYPE.CHAT),
  [LIVE_STAGE_TYPE.TOOL_LOG]: createStageSlot(LIVE_STAGE_TYPE.TOOL_LOG),
});

const stageRegistry = new Map(Object.entries(DEFAULT_STAGES));
let participantsWrapper = DefaultParticipantsSlot;

/**
 * Register or replace the React component rendered for a live stage type.
 *
 * @param {string} stageType
 * @param {import("react").ComponentType<LiveStageProps>} component
 */
export function registerStage(stageType, component) {
  const normalizedStageType = normalizeIdentifier(stageType);
  if (!normalizedStageType) {
    throw new TypeError("Stage type must be a non-empty string.");
  }
  if (!isValidStageComponent(component)) {
    throw new TypeError(
      `Stage component for "${normalizedStageType}" must be a valid React component.`,
    );
  }
  stageRegistry.set(normalizedStageType, component);
}

/**
 * Register or replace the participant lanes wrapper rendered around a stage
 * when `agent.multi_agent` is true.
 *
 * @param {import("react").ComponentType<LiveParticipantsWrapperProps>} component
 */
export function registerParticipantsWrapper(component) {
  if (!isValidStageComponent(component)) {
    throw new TypeError(
      "Participants wrapper must be a valid React component.",
    );
  }
  participantsWrapper = component;
}

/**
 * Restore all built-in stage slots and the default participants wrapper.
 */
export function resetStageRegistry() {
  stageRegistry.clear();
  for (const [stageType, component] of Object.entries(DEFAULT_STAGES)) {
    stageRegistry.set(stageType, component);
  }
  participantsWrapper = DefaultParticipantsSlot;
}

/**
 * Resolve the live stage component and participant wrapping metadata for a
 * run's agent. Prefers `agent.type_stage`, falls back to the canonical
 * connector mapping when `type_stage` is omitted, and defaults unknown stages
 * or connectors to the chat stage with a plain-English fallback note.
 *
 * @param {Partial<LiveRunAgentApi> | null | undefined} agent
 * @returns {ResolvedLiveStage}
 */
export function stageFor(agent) {
  const wrapWithParticipants = Boolean(agent?.multi_agent);
  const resolvedParticipantsWrapper = wrapWithParticipants
    ? participantsWrapper
    : null;
  const requestedStageType = normalizeIdentifier(agent?.type_stage);
  const connector = normalizeIdentifier(agent?.connector);

  let targetStageType = null;
  if (requestedStageType) {
    targetStageType = requestedStageType;
  } else if (
    connector &&
    Object.prototype.hasOwnProperty.call(CONNECTOR_STAGE_MAP, connector)
  ) {
    targetStageType = CONNECTOR_STAGE_MAP[connector];
  }

  const registeredComponent = targetStageType
    ? stageRegistry.get(targetStageType)
    : undefined;

  if (registeredComponent) {
    return {
      stageType: targetStageType,
      Component: registeredComponent,
      ParticipantsWrapper: resolvedParticipantsWrapper,
      wrapWithParticipants,
      isFallback: false,
      fallbackNote: null,
    };
  }

  const unknownIdentifier = requestedStageType || connector;
  return {
    stageType: FALLBACK_STAGE_TYPE,
    Component: stageRegistry.get(FALLBACK_STAGE_TYPE),
    ParticipantsWrapper: resolvedParticipantsWrapper,
    wrapWithParticipants,
    isFallback: true,
    fallbackNote: unknownIdentifier
      ? STAGE_REGISTRY_COPY.fallbackNoteForStage(unknownIdentifier)
      : STAGE_REGISTRY_COPY.fallbackNoteDefault,
  };
}
