import { describe, it, expect } from "vitest";
import {
  CHANGE_STATUS,
  buildAgentDefinitionFileName,
  buildDefinitionDocument,
  classifySaveChanges,
  countLineChanges,
  defaultDerivesPorts,
  definitionToJson,
  describeConfigChange,
  pairNodesByName,
} from "../saveAgentDiff";

function node(id, name, extra = {}) {
  return {
    id,
    name,
    type: extra.type || "atomic",
    prompt_template: extra.prompt_template || {
      model: "gpt-4",
      messages: [{ role: "system", content: extra.prompt || "hello" }],
    },
  };
}

function snapshot(nodes, connections = []) {
  return { nodes, connections };
}

describe("pairNodesByName", () => {
  it("pairs remapped UUIDs by name", () => {
    const { pairs, created, deleted } = pairNodesByName(
      [node("old-1", "Prompt node")],
      [node("new-99", "Prompt node")],
    );
    expect(pairs).toHaveLength(1);
    expect(pairs[0].previous.id).toBe("old-1");
    expect(pairs[0].current.id).toBe("new-99");
    expect(created).toHaveLength(0);
    expect(deleted).toHaveLength(0);
  });
});

describe("classifySaveChanges", () => {
  it("marks created, updated, deleted, rerouted, and unchanged", () => {
    const previous = snapshot(
      [
        node("a", "Prompt node", { prompt: "old instructions" }),
        node("b", "Research Agent"),
        node("c", "Conditional node"),
        node("d", "Output node"),
        node("idle", "Idle node"),
      ],
      [
        { source_node_id: "a", target_node_id: "b" },
        { source_node_id: "b", target_node_id: "d" },
      ],
    );
    const current = snapshot(
      [
        node("a2", "Prompt node", { prompt: "new instructions" }),
        node("b2", "Research Agent"),
        node("d2", "Output node"),
        node("e", "Custom code"),
        node("idle2", "Idle node"),
      ],
      [
        { source_node_id: "a2", target_node_id: "e" },
        { source_node_id: "e", target_node_id: "d2" },
      ],
    );

    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    const byName = Object.fromEntries(
      result.entries.map((entry) => [entry.name, entry]),
    );

    expect(byName["Prompt node"].status).toBe(CHANGE_STATUS.UPDATED);
    expect(byName["Prompt node"].description).toMatch(/prompt/i);
    expect(byName["Research Agent"].status).toBe(CHANGE_STATUS.REROUTED);
    expect(byName["Conditional node"].status).toBe(CHANGE_STATUS.DELETED);
    expect(byName["Custom code"].status).toBe(CHANGE_STATUS.CREATED);
    expect(byName["Output node"].status).toBe(CHANGE_STATUS.REROUTED);
    expect(byName["Idle node"].status).toBe(CHANGE_STATUS.UNCHANGED);
    expect(result.entries.map((entry) => entry.name)).toContain("Idle node");
  });

  it("treats first save with no previous version as all created", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([]),
      currentSnapshot: snapshot([node("n1", "Prompt node")]),
    });
    expect(result.hasBaseline).toBe(false);
    expect(result.entries).toHaveLength(1);
    expect(result.entries[0].status).toBe(CHANGE_STATUS.CREATED);
    expect(result.previousJson).toBeTruthy();
    expect(result.currentJson).toContain("Prompt node");
  });

  it("does not throw when both sides are empty", () => {
    expect(() =>
      classifySaveChanges({
        previousSnapshot: snapshot([]),
        currentSnapshot: snapshot([]),
      }),
    ).not.toThrow();
  });

  it("ignores position-only moves", () => {
    const previous = snapshot([
      {
        id: "a",
        name: "Prompt node",
        type: "atomic",
        position: { x: 0, y: 0 },
      },
    ]);
    const current = snapshot([
      {
        id: "b",
        name: "Prompt node",
        type: "atomic",
        position: { x: 400, y: 20 },
      },
    ]);
    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
  });

  it("treats an unedited prompt node as unchanged across two version details", () => {
    const detailNode = (id, promptVersionId, templateVersion) => ({
      id,
      name: "Prompt node",
      type: "atomic",
      node_template_id: "tpl-prompt",
      config: {},
      ports: [
        {
          id: `${id}-out`,
          key: "response",
          display_name: "response",
          direction: "output",
          data_schema: {},
        },
      ],
      prompt_template: {
        prompt_version_id: promptVersionId,
        model: "gpt-4",
        messages: [{ role: "system", content: "You are a helpful assistant" }],
        template_format: "mustache",
        variable_names: [],
        metadata: {},
        is_draft: false,
        template_version: templateVersion,
        response_schema: null,
        response_format: "text",
        tool_choice: null,
        frequency_penalty: null,
      },
    });
    const result = classifySaveChanges({
      previousSnapshot: { nodes: [detailNode("old", "pv-1", 1)] },
      currentSnapshot: { nodes: [detailNode("new", "pv-2", 2)] },
    });
    expect(result.entries).toHaveLength(1);
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
  });

  it("computes line totals and per-node breakdown", () => {
    const previous = snapshot([node("a", "Prompt node", { prompt: "old" })]);
    const current = snapshot([
      node("a2", "Prompt node", { prompt: "brand new prompt text" }),
      node("b", "Research Agent"),
    ]);
    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    expect(result.totals.added).toBeGreaterThan(0);
    const research = result.perNode.find(
      (row) => row.name === "Research Agent",
    );
    expect(research.added).toBeGreaterThan(0);
    expect(research.removed).toBe(0);
  });
});

describe("definition document", () => {
  it("uses names instead of remapped ids in connections", () => {
    const doc = buildDefinitionDocument(
      snapshot(
        [node("uuid-1", "Prompt node"), node("uuid-2", "Research Agent")],
        [{ source_node_id: "uuid-1", target_node_id: "uuid-2" }],
      ),
    );
    expect(doc.connections).toEqual([
      { from: "Prompt node", to: "Research Agent" },
    ]);
    expect(definitionToJson(doc)).toContain("Prompt node");
    expect(definitionToJson(doc)).not.toContain("uuid-1");
  });
});

describe("buildAgentDefinitionFileName", () => {
  it("slugifies the agent name", () => {
    expect(buildAgentDefinitionFileName("Untitled_1")).toBe(
      "untitled-1-agent.json",
    );
  });

  it("falls back to untitled", () => {
    expect(buildAgentDefinitionFileName("")).toBe("untitled-agent.json");
  });
});

describe("countLineChanges", () => {
  it("counts added and removed lines", () => {
    const { added, removed } = countLineChanges("a\nb\n", "a\nc\n");
    expect(added).toBe(1);
    expect(removed).toBe(1);
  });
});

// Generic nodes as the version detail API serves them.
function genericNode(id, name, config, ports = []) {
  return { id, name, type: "atomic", config, prompt_template: null, ports };
}

const branchPort = (name) => ({
  id: `p-${name}`,
  key: name,
  display_name: name,
  direction: "output",
  data_schema: {},
});

describe("generic node config", () => {
  it("marks a config-only edit as updated and names the changed paths", () => {
    const previous = snapshot([
      genericNode("a", "Router", { branches: [{ id: "b1", label: "Refund" }] }),
    ]);
    const current = snapshot([
      genericNode("z", "Router", { branches: [{ id: "b1", label: "Return" }] }),
    ]);
    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UPDATED);
    expect(result.entries[0].description).toMatch(/^Config changed: /);
    expect(result.entries[0].description).toContain("label");
    expect(result.currentJson).toContain('"Return"');
    expect(result.previousJson).toContain('"Refund"');
  });

  it("keeps an unchanged config as no changes", () => {
    const config = { timeout_ms: 1000 };
    const result = classifySaveChanges({
      previousSnapshot: snapshot([genericNode("a", "Code", config)]),
      currentSnapshot: snapshot([genericNode("b", "Code", { ...config })]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
  });

  it("skips server-derived ports, so a port id or order change is no diff", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([
        genericNode("a", "Router", { n: 2 }, [branchPort("refund")]),
      ]),
      currentSnapshot: snapshot([
        genericNode("b", "Router", { n: 2 }, [
          branchPort("refund"),
          branchPort("else"),
        ]),
      ]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
    expect(result.currentJson).not.toContain('"else"');
  });

  it("takes an injected derivesPorts predicate", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([
        genericNode("a", "Router", { n: 2 }, [branchPort("refund")]),
      ]),
      currentSnapshot: snapshot([
        genericNode("b", "Router", { n: 2 }, [branchPort("else")]),
      ]),
      derivesPorts: () => false,
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UPDATED);
    expect(result.entries[0].description).toBe("Ports changed");
  });

  it("defaultDerivesPorts follows the flag, then the node kind", () => {
    expect(defaultDerivesPorts({ derives_ports: true })).toBe(true);
    expect(
      defaultDerivesPorts({ derives_ports: false, config: { a: 1 } }),
    ).toBe(false);
    expect(defaultDerivesPorts(genericNode("a", "A", { a: 1 }))).toBe(true);
    expect(defaultDerivesPorts(genericNode("a", "A", {}))).toBe(false);
    expect(defaultDerivesPorts(node("a", "Prompt"))).toBe(false);
    expect(defaultDerivesPorts({ type: "subgraph", config: { a: 1 } })).toBe(
      false,
    );
  });

  it("keeps prompt node bodies free of config", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([{ ...node("a", "P"), config: { x: 1 } }]),
      currentSnapshot: snapshot([{ ...node("b", "P"), config: { x: 2 } }]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
  });
});

describe("connection ports", () => {
  const nodes = (suffix) => [
    genericNode(`r${suffix}`, "Router", { n: 1 }),
    node(`t${suffix}`, "Refund step"),
  ];

  it("reroutes when only the branch of a connection changes", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot(nodes("1"), [
        {
          source_node_id: "r1",
          target_node_id: "t1",
          source_port_name: "refund",
        },
      ]),
      currentSnapshot: snapshot(nodes("2"), [
        {
          source_node_id: "r2",
          target_node_id: "t2",
          source_port_name: "else",
        },
      ]),
    });
    const byName = Object.fromEntries(
      result.entries.map((e) => [e.name, e.status]),
    );
    expect(byName.Router).toBe(CHANGE_STATUS.REROUTED);
    expect(byName["Refund step"]).toBe(CHANGE_STATUS.REROUTED);
    expect(result.currentDocument.connections).toEqual([
      { from: "Router", to: "Refund step", port: "else" },
    ]);
  });

  it("omits the port key when the connection has none", () => {
    const doc = buildDefinitionDocument(
      snapshot(nodes("1"), [{ source_node_id: "r1", target_node_id: "t1" }]),
    );
    expect(doc.connections).toEqual([{ from: "Router", to: "Refund step" }]);
  });
});

describe("prompt settings", () => {
  it("counts a penalty change as a model settings change", () => {
    const withPenalty = (value) => ({
      model: "gpt-4",
      messages: [{ role: "system", content: "hi" }],
      frequency_penalty: value,
    });
    const result = classifySaveChanges({
      previousSnapshot: snapshot([
        node("a", "P", { prompt_template: withPenalty(0) }),
      ]),
      currentSnapshot: snapshot([
        node("b", "P", { prompt_template: withPenalty(0.5) }),
      ]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UPDATED);
    expect(result.entries[0].description).toBe("Model settings changed");
  });
});

describe("describeConfigChange", () => {
  it("returns null for equal configs", () => {
    expect(describeConfigChange({ a: 1 }, { a: 1 })).toBeNull();
  });

  it("lists at most three paths", () => {
    expect(describeConfigChange({}, { a: 1, b: 2, c: 3, d: 4, e: 5 })).toBe(
      "Config changed: a, b, c and 2 more",
    );
  });
});

describe("editor normalisation", () => {
  it("ignores an added empty system message, unset tools and port order", () => {
    const ports = [
      { key: "response", display_name: "response", direction: "output" },
      { key: "custom", display_name: "customer", direction: "input" },
    ];
    const saved = {
      ...node("a", "greeter"),
      ports,
      prompt_template: {
        model: "gpt-4",
        messages: [{ role: "user", content: "Greet {{customer}}" }],
        tools: null,
        tool_choice: null,
      },
    };
    const edited = {
      ...node("b", "greeter"),
      ports: [...ports].reverse(),
      prompt_template: {
        model: "gpt-4",
        messages: [
          { role: "system", content: [{ type: "text", text: "" }] },
          {
            role: "user",
            content: [{ type: "text", text: "Greet {{customer}}" }],
          },
        ],
        tools: [],
        tool_choice: "auto",
      },
    };
    const result = classifySaveChanges({
      previousSnapshot: snapshot([saved]),
      currentSnapshot: snapshot([edited]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
  });
});
