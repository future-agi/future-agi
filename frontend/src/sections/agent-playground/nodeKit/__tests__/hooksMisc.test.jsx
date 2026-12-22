/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, beforeEach, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { render, screen } from "src/utils/test-utils";
import useNodeTypeCard from "../useNodeTypeCard";
import useRunOutputSpec from "../useRunOutputSpec";
import { useCanvasNodeTypes } from "../canvasNodeTypes";
import GenericNode from "../GenericNode";
import { CARD_OVERRIDES } from "../overrides/cards";
import { useNodeTemplateStore } from "../templateStore";
import NodeCard from "../../components/NodeCard";
import { ALL_TEMPLATES, HTTP_TEMPLATE } from "./fixtures";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="iconify" data-icon={icon} />,
}));
vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid="svg" data-src={src} />,
}));

beforeEach(() => {
  useNodeTemplateStore.setState({ templates: ALL_TEMPLATES, loaded: true });
});

describe("useNodeTypeCard", () => {
  it("reads override cards from the served template or the palette entry", () => {
    expect(
      renderHook(() => useNodeTypeCard("llm_prompt")).result.current,
    ).toEqual({
      id: "llm_prompt",
      title: "LLM Prompt",
      description: "Prompt a model",
      icon: "solar:chat-round-line-linear",
      color: "text.secondary",
    });
    expect(
      renderHook(() => useNodeTypeCard("agent")).result.current,
    ).toMatchObject({
      title: "Agent node",
      iconSrc: "/assets/icons/navbar/ic_agents.svg",
    });
  });

  it("returns the template card, or an unavailable one", () => {
    expect(
      renderHook(() => useNodeTypeCard("web_fetch")).result.current,
    ).toMatchObject({ title: "HTTP request", icon: "solar:global-linear" });
    expect(
      renderHook(() => useNodeTypeCard("code_execution")).result.current,
    ).toMatchObject({
      icon: "solar:forbidden-circle-linear",
      description: "Code execution is turned off on this deployment.",
    });
    expect(
      renderHook(() => useNodeTypeCard("gone")).result.current,
    ).toMatchObject({
      title: "gone",
      description: "This step type is not available.",
    });
  });

  it("stays neutral before templates load", () => {
    useNodeTemplateStore.setState({ templates: [], loaded: false });
    expect(
      renderHook(() => useNodeTypeCard("gone")).result.current,
    ).toMatchObject({ icon: "solar:box-linear", description: "" });
  });
});

describe("useCanvasNodeTypes", () => {
  it("maps override cards and every other type to GenericNode, stably", () => {
    const nodes = [
      { id: "a", type: "llm_prompt" },
      { id: "b", type: "web_fetch" },
    ];
    const { result, rerender } = renderHook(
      ({ list }) => useCanvasNodeTypes(list),
      { initialProps: { list: nodes } },
    );
    expect(result.current.llm_prompt).toBe(CARD_OVERRIDES.llm_prompt);
    expect(result.current.agent).toBe(CARD_OVERRIDES.agent);
    expect(result.current.web_fetch).toBe(GenericNode);
    const first = result.current;
    rerender({ list: [...nodes] });
    expect(result.current).toBe(first);
    rerender({ list: [...nodes, { id: "c", type: "conditional" }] });
    expect(result.current.conditional).toBe(GenericNode);
    expect(result.current).not.toBe(first);
  });
});

describe("useRunOutputSpec", () => {
  it("reads run_output of a generic template by name", () => {
    expect(
      renderHook(() => useRunOutputSpec("web_fetch")).result.current,
    ).toEqual(HTTP_TEMPLATE.presentation.run_output);
    expect(
      renderHook(() => useRunOutputSpec("llm_prompt")).result.current,
    ).toBeNull();
    expect(renderHook(() => useRunOutputSpec(null)).result.current).toBeNull();
    expect(
      renderHook(() => useRunOutputSpec("missing")).result.current,
    ).toBeNull();
  });
});

describe("NodeCard icons", () => {
  it("renders an Iconify icon for template cards and the svg for llm", () => {
    const { rerender } = render(
      <NodeCard
        node={{
          id: "web_fetch",
          title: "HTTP",
          icon: "solar:global-linear",
        }}
      />,
    );
    expect(screen.getByTestId("iconify")).toHaveAttribute(
      "data-icon",
      "solar:global-linear",
    );
    rerender(
      <NodeCard
        node={{
          id: "llm_prompt",
          title: "LLM",
          iconSrc: "/assets/icons/ic_chat_single.svg",
        }}
      />,
    );
    expect(screen.getByTestId("svg")).toBeInTheDocument();
  });
});
