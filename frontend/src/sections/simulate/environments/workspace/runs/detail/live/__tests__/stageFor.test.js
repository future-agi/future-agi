/* eslint-disable react/prop-types */
import { createElement, forwardRef, memo } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import { LIVE_VIEW_FIXTURES } from "src/api/simulate-environments/__mocks__/liveView";
import {
  CONNECTOR_STAGE_MAP,
  FALLBACK_STAGE_TYPE,
  LIVE_AGENT_CONNECTOR,
  LIVE_STAGE_TYPE,
  STAGE_REGISTRY_COPY,
} from "../stageRegistry.constants";
import {
  registerParticipantsWrapper,
  registerStage,
  resetStageRegistry,
  stageFor,
} from "../stageFor";

afterEach(() => {
  resetStageRegistry();
});

describe("stageRegistry.constants", () => {
  it("defines the canonical live stage types and agent connectors from the contract", () => {
    expect(Object.values(LIVE_STAGE_TYPE)).toEqual([
      "call",
      "chat",
      "tool_log",
    ]);
    expect(Object.values(LIVE_AGENT_CONNECTOR)).toEqual([
      "livekit",
      "vapi",
      "retell",
      "retell_chat",
      "phone",
      "auto",
      "hosted_agent",
      "mcp_client",
      "remote",
      "github",
      "archive",
    ]);
    expect(FALLBACK_STAGE_TYPE).toBe(LIVE_STAGE_TYPE.CHAT);
  });
});

describe("stageFor", () => {
  describe("in-scope stage and connector resolution", () => {
    const CONNECTOR_CASES = [
      [LIVE_AGENT_CONNECTOR.VAPI, LIVE_STAGE_TYPE.CALL],
      [LIVE_AGENT_CONNECTOR.RETELL, LIVE_STAGE_TYPE.CALL],
      [LIVE_AGENT_CONNECTOR.LIVEKIT, LIVE_STAGE_TYPE.CALL],
      [LIVE_AGENT_CONNECTOR.PHONE, LIVE_STAGE_TYPE.CALL],
      [LIVE_AGENT_CONNECTOR.GITHUB, LIVE_STAGE_TYPE.CHAT],
      [LIVE_AGENT_CONNECTOR.ARCHIVE, LIVE_STAGE_TYPE.CHAT],
      [LIVE_AGENT_CONNECTOR.REMOTE, LIVE_STAGE_TYPE.CHAT],
      [LIVE_AGENT_CONNECTOR.HOSTED_AGENT, LIVE_STAGE_TYPE.CHAT],
      [LIVE_AGENT_CONNECTOR.RETELL_CHAT, LIVE_STAGE_TYPE.CHAT],
      [LIVE_AGENT_CONNECTOR.MCP_CLIENT, LIVE_STAGE_TYPE.TOOL_LOG],
    ];

    it.each(CONNECTOR_CASES)(
      "resolves explicit type_stage for connector %s to %s",
      (connector, expectedStageType) => {
        const resolved = stageFor({
          type_stage: expectedStageType,
          connector,
          provider: null,
          multi_agent: false,
        });

        expect(resolved.stageType).toBe(expectedStageType);
        expect(typeof resolved.Component).toBe("function");
        expect(resolved.wrapWithParticipants).toBe(false);
        expect(resolved.ParticipantsWrapper).toBeNull();
        expect(resolved.isFallback).toBe(false);
        expect(resolved.fallbackNote).toBeNull();
      },
    );

    it.each(CONNECTOR_CASES)(
      "falls back to CONNECTOR_STAGE_MAP when type_stage is omitted for connector %s -> %s",
      (connector, expectedStageType) => {
        expect(CONNECTOR_STAGE_MAP[connector]).toBe(expectedStageType);

        const resolved = stageFor({
          connector,
          provider: null,
          multi_agent: false,
        });

        expect(resolved.stageType).toBe(expectedStageType);
        expect(resolved.isFallback).toBe(false);
        expect(resolved.fallbackNote).toBeNull();
      },
    );

    it("resolves the live view snapshot contract agent fixture", () => {
      const resolved = stageFor(LIVE_VIEW_FIXTURES.snapshotRunning.run.agent);

      expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CALL);
      expect(resolved.wrapWithParticipants).toBe(false);
      expect(resolved.isFallback).toBe(false);
      expect(resolved.fallbackNote).toBeNull();
    });

    it("prefers explicit agent.type_stage over connector mapping", () => {
      const resolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        provider: "vapi",
        multi_agent: false,
      });

      expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CALL);
      expect(resolved.isFallback).toBe(false);
      expect(resolved.fallbackNote).toBeNull();
    });

    it("resolves connector auto when the backend supplies an explicit type_stage", () => {
      const resolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.AUTO,
        provider: null,
        multi_agent: false,
      });

      expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(resolved.isFallback).toBe(false);
      expect(resolved.fallbackNote).toBeNull();
    });

    it("returns stable component references across repeated calls", () => {
      const first = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
        multi_agent: true,
      });
      const second = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
        multi_agent: true,
      });

      expect(first.Component).toBe(second.Component);
      expect(first.ParticipantsWrapper).toBe(second.ParticipantsWrapper);
    });
  });

  describe("multi-agent participant wrapping", () => {
    it("sets wrapWithParticipants and returns a pass-through default wrapper when multi_agent is true", () => {
      const resolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.VAPI,
        multi_agent: true,
      });

      expect(resolved.wrapWithParticipants).toBe(true);
      expect(resolved.ParticipantsWrapper).not.toBeNull();

      const { Component, ParticipantsWrapper } = resolved;
      render(
        createElement(
          ParticipantsWrapper,
          { stageType: resolved.stageType },
          createElement(Component, {
            isFallback: resolved.isFallback,
            fallbackNote: resolved.fallbackNote,
          }),
        ),
      );

      expect(screen.getByTestId("live-stage-slot-call")).toBeInTheDocument();
    });

    it("wraps any stage including tool_log and fallback chat when multi_agent is true", () => {
      const toolResolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.TOOL_LOG,
        connector: LIVE_AGENT_CONNECTOR.MCP_CLIENT,
        multi_agent: true,
      });
      const fallbackResolved = stageFor({
        type_stage: "browser",
        connector: LIVE_AGENT_CONNECTOR.REMOTE,
        multi_agent: true,
      });

      expect(toolResolved.wrapWithParticipants).toBe(true);
      expect(toolResolved.ParticipantsWrapper).not.toBeNull();
      expect(fallbackResolved.wrapWithParticipants).toBe(true);
      expect(fallbackResolved.ParticipantsWrapper).not.toBeNull();
      expect(fallbackResolved.isFallback).toBe(true);
    });

    it("uses a custom wrapper registered via registerParticipantsWrapper", () => {
      function CustomParticipantLanes({ stageType, children }) {
        return createElement(
          "section",
          {
            "data-testid": "participant-lanes",
            "data-wrapped-stage": stageType,
          },
          children,
        );
      }

      registerParticipantsWrapper(CustomParticipantLanes);

      const multiAgentResolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: true,
      });
      const singleAgentResolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CHAT,
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: false,
      });

      expect(multiAgentResolved.ParticipantsWrapper).toBe(
        CustomParticipantLanes,
      );
      expect(singleAgentResolved.ParticipantsWrapper).toBeNull();

      render(
        createElement(
          multiAgentResolved.ParticipantsWrapper,
          { stageType: multiAgentResolved.stageType },
          createElement(multiAgentResolved.Component, {}),
        ),
      );

      const wrapperElement = screen.getByTestId("participant-lanes");
      expect(wrapperElement).toHaveAttribute(
        "data-wrapped-stage",
        LIVE_STAGE_TYPE.CHAT,
      );
      expect(screen.getByTestId("live-stage-slot-chat")).toBeInTheDocument();
    });
  });

  describe("unknown stage and defensive fallbacks", () => {
    it("falls back to chat with a plain-English note for an unregistered type_stage even if connector is known", () => {
      const resolved = stageFor({
        type_stage: "browser",
        connector: LIVE_AGENT_CONNECTOR.REMOTE,
        multi_agent: false,
      });

      expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(resolved.isFallback).toBe(true);
      expect(resolved.fallbackNote).toBe(
        STAGE_REGISTRY_COPY.fallbackNoteForStage("browser"),
      );

      render(
        createElement(resolved.Component, {
          isFallback: resolved.isFallback,
          fallbackNote: resolved.fallbackNote,
        }),
      );
      expect(screen.getByText(resolved.fallbackNote)).toBeInTheDocument();
    });

    it("falls back to chat with a note for an unknown connector when type_stage is omitted", () => {
      const blandResolved = stageFor({
        connector: "bland",
        multi_agent: false,
      });
      const autoWithoutStageResolved = stageFor({
        connector: LIVE_AGENT_CONNECTOR.AUTO,
        multi_agent: false,
      });

      expect(blandResolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(blandResolved.isFallback).toBe(true);
      expect(blandResolved.fallbackNote).toBe(
        STAGE_REGISTRY_COPY.fallbackNoteForStage("bland"),
      );

      expect(autoWithoutStageResolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(autoWithoutStageResolved.isFallback).toBe(true);
      expect(autoWithoutStageResolved.fallbackNote).toBe(
        STAGE_REGISTRY_COPY.fallbackNoteForStage(LIVE_AGENT_CONNECTOR.AUTO),
      );
    });

    it.each([
      null,
      undefined,
      {},
      { type_stage: "", connector: "" },
      { type_stage: "   ", connector: "   " },
      { type_stage: 123, connector: null },
      "not-an-agent",
    ])(
      "falls back safely with default note for malformed input %j",
      (agent) => {
        const resolved = stageFor(agent);

        expect(resolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
        expect(resolved.wrapWithParticipants).toBe(false);
        expect(resolved.ParticipantsWrapper).toBeNull();
        expect(resolved.isFallback).toBe(true);
        expect(resolved.fallbackNote).toBe(
          STAGE_REGISTRY_COPY.fallbackNoteDefault,
        );
      },
    );

    it.each(["__proto__", "constructor", "toString"])(
      "ignores Object.prototype property %s as connector or type_stage",
      (propertyName) => {
        const byConnector = stageFor({ connector: propertyName });
        const byStage = stageFor({ type_stage: propertyName });

        expect(byConnector.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
        expect(byConnector.isFallback).toBe(true);
        expect(byStage.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
        expect(byStage.isFallback).toBe(true);
      },
    );
  });

  describe("registerStage pluggability", () => {
    it("allows built-in stages to be replaced cleanly by real stage components", () => {
      function CustomCallPlayer() {
        return createElement("div", { "data-testid": "call-player" }, "Call");
      }
      function CustomThreadView({ fallbackNote }) {
        return createElement(
          "div",
          { "data-testid": "thread-view" },
          fallbackNote || "Thread",
        );
      }
      function CustomToolLog() {
        return createElement("div", { "data-testid": "tool-log" }, "Tools");
      }

      registerStage(LIVE_STAGE_TYPE.CALL, CustomCallPlayer);
      registerStage(LIVE_STAGE_TYPE.CHAT, CustomThreadView);
      registerStage(LIVE_STAGE_TYPE.TOOL_LOG, CustomToolLog);

      expect(
        stageFor({
          type_stage: LIVE_STAGE_TYPE.CALL,
          connector: LIVE_AGENT_CONNECTOR.VAPI,
        }).Component,
      ).toBe(CustomCallPlayer);
      expect(
        stageFor({
          type_stage: LIVE_STAGE_TYPE.CHAT,
          connector: LIVE_AGENT_CONNECTOR.GITHUB,
        }).Component,
      ).toBe(CustomThreadView);
      expect(
        stageFor({
          type_stage: LIVE_STAGE_TYPE.TOOL_LOG,
          connector: LIVE_AGENT_CONNECTOR.MCP_CLIENT,
        }).Component,
      ).toBe(CustomToolLog);

      const fallback = stageFor({ type_stage: "terminal" });
      expect(fallback.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(fallback.Component).toBe(CustomThreadView);
      expect(fallback.isFallback).toBe(true);
      expect(fallback.fallbackNote).toBe(
        STAGE_REGISTRY_COPY.fallbackNoteForStage("terminal"),
      );
    });

    it("supports registering future stage types such as browser and terminal", () => {
      function FutureBrowserStage() {
        return createElement("div", { "data-testid": "browser-stage" });
      }
      function FutureTerminalStage() {
        return createElement("div", { "data-testid": "terminal-stage" });
      }

      registerStage("browser", FutureBrowserStage);
      registerStage("terminal", FutureTerminalStage);

      const browserResolved = stageFor({
        type_stage: "browser",
        connector: LIVE_AGENT_CONNECTOR.REMOTE,
        multi_agent: false,
      });
      const terminalResolved = stageFor({
        type_stage: "terminal",
        connector: LIVE_AGENT_CONNECTOR.GITHUB,
        multi_agent: true,
      });

      expect(browserResolved.stageType).toBe("browser");
      expect(browserResolved.Component).toBe(FutureBrowserStage);
      expect(browserResolved.isFallback).toBe(false);
      expect(browserResolved.fallbackNote).toBeNull();

      expect(terminalResolved.stageType).toBe("terminal");
      expect(terminalResolved.Component).toBe(FutureTerminalStage);
      expect(terminalResolved.wrapWithParticipants).toBe(true);
      expect(terminalResolved.isFallback).toBe(false);
      expect(terminalResolved.fallbackNote).toBeNull();
    });

    it("accepts React.memo and React.forwardRef components", () => {
      const MemoStage = memo(function MemoCallStage() {
        return createElement("div", null, "Memo");
      });
      const ForwardedWrapper = forwardRef(function ForwardedParticipants(
        { children },
        ref,
      ) {
        return createElement("div", { ref }, children);
      });

      registerStage(LIVE_STAGE_TYPE.CALL, MemoStage);
      registerParticipantsWrapper(ForwardedWrapper);

      const resolved = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
        connector: LIVE_AGENT_CONNECTOR.LIVEKIT,
        multi_agent: true,
      });

      expect(resolved.Component).toBe(MemoStage);
      expect(resolved.ParticipantsWrapper).toBe(ForwardedWrapper);
    });

    it("rejects invalid stage types and non-component values with TypeError", () => {
      const ValidComponent = () => null;

      expect(() => registerStage("", ValidComponent)).toThrow(TypeError);
      expect(() => registerStage("   ", ValidComponent)).toThrow(TypeError);
      expect(() => registerStage(null, ValidComponent)).toThrow(TypeError);
      expect(() => registerStage(LIVE_STAGE_TYPE.CALL, null)).toThrow(
        TypeError,
      );
      expect(() => registerStage(LIVE_STAGE_TYPE.CALL, {})).toThrow(TypeError);
      expect(() =>
        registerStage(LIVE_STAGE_TYPE.CALL, createElement("div")),
      ).toThrow(TypeError);
      expect(() => registerParticipantsWrapper(null)).toThrow(TypeError);
      expect(() => registerParticipantsWrapper(createElement("div"))).toThrow(
        TypeError,
      );
    });

    it("restores built-in slots and removes custom stages on resetStageRegistry", () => {
      const defaultCallComponent = stageFor({
        type_stage: LIVE_STAGE_TYPE.CALL,
      }).Component;
      const CustomCall = () => null;
      const CustomBrowser = () => null;

      registerStage(LIVE_STAGE_TYPE.CALL, CustomCall);
      registerStage("browser", CustomBrowser);
      resetStageRegistry();

      const callResolved = stageFor({ type_stage: LIVE_STAGE_TYPE.CALL });
      const browserResolved = stageFor({ type_stage: "browser" });

      expect(callResolved.Component).toBe(defaultCallComponent);
      expect(browserResolved.stageType).toBe(LIVE_STAGE_TYPE.CHAT);
      expect(browserResolved.isFallback).toBe(true);
    });
  });
});
