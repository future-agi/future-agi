import { describe, it, expect, beforeEach } from "vitest";
import { act, renderHook } from "@testing-library/react";
import {
  NODE_KINDS,
  resolveNodeType,
  UNAVAILABLE_REASON,
  useNodeTypes,
} from "../registry";
import {
  getNodeTemplate,
  setNodeTemplates,
  useNodeTemplateStore,
} from "../templateStore";
import { templatesToPaletteCards } from "../templateShape";
import { resolveNodeColor, resolveNodeIcon } from "../icons";
import { getPayloadOverride, isGenericNodeType } from "../overrides/payloads";
import { isOverrideType } from "../overrides/names";
import { parseVersionResponse } from "../../utils/versionPayloadUtils";
import { withOverridePaletteEntries } from "../overrides/palette";
import { ALL_TEMPLATES, CODE_TEMPLATE_OFF, HTTP_TEMPLATE } from "./fixtures";

const types = (templates, loaded = true) => {
  useNodeTemplateStore.setState({ templates, loaded });
  return renderHook(() => useNodeTypes()).result.current;
};

beforeEach(() => {
  useNodeTemplateStore.setState({ templates: [], loaded: false });
});

describe("node-type registry", () => {
  it("classifies override, generic and unavailable templates from served blocks", () => {
    const { byName, loaded } = types(ALL_TEMPLATES);
    expect(loaded).toBe(true);
    expect(byName.llm_prompt).toMatchObject({
      kind: NODE_KINDS.OVERRIDE,
      title: "LLM Prompt",
      description: "Prompt a model",
      icon: "solar:chat-round-line-linear",
    });
    expect(byName.web_fetch).toMatchObject({
      kind: NODE_KINDS.GENERIC,
      derivesPorts: true,
      icon: "solar:global-linear",
      color: "text.secondary",
      title: "HTTP request",
      presentation: HTTP_TEMPLATE.presentation,
      form: HTTP_TEMPLATE.form,
      reason: null,
    });
    expect(byName.conditional.presentation.output_handles).toBe("per_port");
    expect(byName.code_execution).toMatchObject({
      kind: NODE_KINDS.UNAVAILABLE,
      reason: "Code execution is turned off on this deployment.",
    });
  });

  it("falls back to a fixed reason when a disabled template gives none", () => {
    const { byName } = types([
      {
        ...CODE_TEMPLATE_OFF,
        availability: { palette: false, editable: false, reason: null },
      },
    ]);
    expect(byName.code_execution.reason).toBe(UNAVAILABLE_REASON);
  });

  it("adds the agent override from its palette entry, with no template", () => {
    const { byName } = types([]);
    expect(byName.agent).toMatchObject({
      kind: NODE_KINDS.OVERRIDE,
      presentation: null,
      title: "Agent node",
      iconSrc: "/assets/icons/navbar/ic_agents.svg",
    });
  });

  it("resolves unknown types as unavailable once loaded, pending before", () => {
    const loaded = types(ALL_TEMPLATES);
    expect(resolveNodeType(loaded, "nope")).toMatchObject({
      kind: NODE_KINDS.UNAVAILABLE,
      reason: UNAVAILABLE_REASON,
      presentation: null,
    });
    const pending = types([], false);
    expect(resolveNodeType(pending, "nope")).toMatchObject({
      kind: NODE_KINDS.PENDING,
      reason: null,
    });
    expect(resolveNodeType(undefined, "x").kind).toBe(NODE_KINDS.PENDING);
  });

  it("re-renders when the template store fills", () => {
    const { result } = renderHook(() => useNodeTypes());
    expect(result.current.loaded).toBe(false);
    act(() => setNodeTemplates([HTTP_TEMPLATE]));
    expect(result.current.byName.web_fetch.kind).toBe(NODE_KINDS.GENERIC);
    expect(getNodeTemplate("web_fetch")).toBe(HTTP_TEMPLATE);
    expect(getNodeTemplate("missing")).toBeUndefined();
    act(() => setNodeTemplates(null));
    expect(useNodeTemplateStore.getState().templates).toEqual([]);
  });
});

describe("palette cards", () => {
  it("read the served name, description and presentation, skipping palette:false", () => {
    const cards = templatesToPaletteCards(ALL_TEMPLATES);
    expect(cards.map((c) => c.id)).toEqual([
      "llm_prompt",
      "conditional",
      "web_fetch",
    ]);
    expect(cards[0]).toEqual({
      id: "llm_prompt",
      node_template_id: "tpl-llm",
      title: "LLM Prompt",
      description: "Prompt a model",
      order: 10,
      icon: "solar:chat-round-line-linear",
      color: "text.secondary",
    });
    expect(cards[1]).toEqual({
      id: "conditional",
      node_template_id: "tpl-cond",
      title: "If/Else",
      description: "Route the workflow",
      order: 30,
      color: "status.info.fg",
      icon: "solar:routing-2-linear",
    });
    // The Agent entry slots in after llm_prompt by palette order.
    expect(withOverridePaletteEntries(cards).map((c) => c.id)).toEqual([
      "llm_prompt",
      "agent",
      "conditional",
      "web_fetch",
    ]);
    expect(withOverridePaletteEntries().map((c) => c.id)).toEqual(["agent"]);
  });
});

describe("icon vocabulary", () => {
  it("maps known keys and falls back to generic / neutral", () => {
    expect(resolveNodeIcon("branch")).toBe("solar:routing-2-linear");
    expect(resolveNodeIcon("https://evil.example/x.svg")).toBe(
      "solar:box-linear",
    );
    expect(resolveNodeIcon("toString")).toBe("solar:box-linear");
    expect(resolveNodeIcon(undefined)).toBe("solar:box-linear");
    expect(resolveNodeColor("danger")).toBe("status.danger.fg");
    expect(resolveNodeColor("#ff0000")).toBe("text.secondary");
  });
});

describe("override types", () => {
  it("knows which types are overrides and which are generic", () => {
    expect(isOverrideType("llm_prompt")).toBe(true);
    expect(isOverrideType("agent")).toBe(true);
    expect(isGenericNodeType("web_fetch")).toBe(true);
    expect(isGenericNodeType("llm_prompt")).toBe(false);
    expect(isGenericNodeType("")).toBe(false);
    expect(isGenericNodeType(undefined)).toBe(false);
    expect(getPayloadOverride("web_fetch")).toBeNull();
  });

  it("types an atomic node by its served node_template_name", () => {
    const { nodes } = parseVersionResponse({
      nodes: [
        { id: "a", type: "atomic", node_template_name: "llm_prompt" },
        { id: "b", type: "atomic", node_template_name: "web_fetch" },
        { id: "c", type: "subgraph" },
      ],
    });
    expect(nodes.map((n) => n.type)).toEqual([
      "llm_prompt",
      "web_fetch",
      "agent",
    ]);
    expect(getPayloadOverride(nodes[0].type)).toBe(
      getPayloadOverride("llm_prompt"),
    );
    expect(getPayloadOverride(nodes[1].type)).toBeNull();
  });
});
