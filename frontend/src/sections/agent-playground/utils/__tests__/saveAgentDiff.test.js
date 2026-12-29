import { describe, it, expect } from "vitest";
import {
  CHANGE_STATUS,
  buildAgentDefinitionFileName,
  buildDefinitionDocument,
  classifySaveChanges,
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

  it("counts per-node lines for each node when two share a name", () => {
    const previous = snapshot([
      node("a", "Twin", { prompt: "same" }),
      node("b", "Twin", { prompt: "old second" }),
    ]);
    const current = snapshot([
      node("a2", "Twin", { prompt: "same" }),
      node("b2", "Twin", { prompt: "new second prompt" }),
    ]);
    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    const twins = result.perNode.filter((row) => row.name === "Twin");
    expect(twins).toHaveLength(2);
    const changed = twins.filter((row) => row.added || row.removed);
    expect(changed).toHaveLength(1);
    expect(changed[0].id).toBe("b2");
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

describe("line counts", () => {
  const count = (rows, type) => rows.filter((row) => row.type === type).length;
  const sum = (rows, key) => rows.reduce((total, row) => total + row[key], 0);

  it("totals equal the highlighted rows and the per-node plus other counts", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot(
        [
          node("a", "Alpha", { prompt: "old" }),
          node("b", "Beta"),
          node("c", "Gamma"),
          node("d", "Delta"),
        ],
        [
          { source_node_id: "a", target_node_id: "b" },
          { source_node_id: "b", target_node_id: "c" },
        ],
      ),
      currentSnapshot: snapshot(
        [
          node("a2", "Alpha", { prompt: "brand new prompt" }),
          node("b2", "Beta"),
          node("c2", "Gamma"),
          node("z2", "Zeta"),
        ],
        [
          { source_node_id: "a2", target_node_id: "c2" },
          { source_node_id: "b2", target_node_id: "z2" },
        ],
      ),
    });
    const { totals, aligned, perNode, connectionLines } = result;
    expect(totals.added).toBe(count(aligned.right, "added"));
    expect(totals.removed).toBe(count(aligned.left, "removed"));
    expect(totals.added).toBe(sum(perNode, "added") + connectionLines.added);
    expect(totals.removed).toBe(
      sum(perNode, "removed") + connectionLines.removed,
    );
    expect(connectionLines.added).toBeGreaterThan(0);
  });

  it("counts a created or deleted node's own lines, with no connection lines", () => {
    const bodyLines = (doc, name) =>
      definitionToJson(doc.nodes.find((body) => body.name === name))
        .trimEnd()
        .split("\n").length;
    const rows = (result) =>
      Object.fromEntries(result.perNode.map((row) => [row.name, row]));

    const created = classifySaveChanges({
      previousSnapshot: snapshot([node("a", "Alpha")]),
      currentSnapshot: snapshot([node("a2", "Alpha"), node("z2", "Zeta")]),
    });
    expect(rows(created).Zeta).toMatchObject({
      added: bodyLines(created.currentDocument, "Zeta"),
      removed: 0,
    });
    expect(rows(created).Alpha).toMatchObject({ added: 0, removed: 0 });
    expect(created.connectionLines).toEqual({ added: 0, removed: 0 });

    const deleted = classifySaveChanges({
      previousSnapshot: snapshot([node("a", "Alpha"), node("d", "Delta")]),
      currentSnapshot: snapshot([node("a2", "Alpha")]),
    });
    expect(rows(deleted).Delta).toMatchObject({
      added: 0,
      removed: bodyLines(deleted.previousDocument, "Delta"),
    });
    expect(rows(deleted).Alpha).toMatchObject({ added: 0, removed: 0 });
    expect(deleted.connectionLines).toEqual({ added: 0, removed: 0 });
  });

  it("does not highlight a line that only gains a trailing comma", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([node("a", "Alpha")]),
      currentSnapshot: snapshot([node("a2", "Alpha"), node("z2", "Zeta")]),
    });
    const index = result.aligned.right.findIndex(
      (row) => row.text === "    },",
    );
    expect(index).toBeGreaterThan(-1);
    expect(result.aligned.right[index].type).toBe("unchanged");
    expect(result.aligned.left[index]).toMatchObject({
      text: "    }",
      type: "unchanged",
    });
  });

  it("gives unchanged and rerouted nodes no line changes", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot(
        [node("a", "Alpha"), node("b", "Beta")],
        [{ source_node_id: "a", target_node_id: "b" }],
      ),
      currentSnapshot: snapshot([
        node("a2", "Alpha"),
        node("b2", "Beta"),
        node("z2", "Zeta"),
      ]),
    });
    const byName = Object.fromEntries(
      result.perNode.map((row) => [row.name, row]),
    );
    expect(byName.Alpha.status).toBe(CHANGE_STATUS.REROUTED);
    expect(byName.Alpha).toMatchObject({ added: 0, removed: 0 });
    expect(byName.Beta).toMatchObject({ added: 0, removed: 0 });
    expect(byName.Zeta.added).toBeGreaterThan(0);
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

  it("skips ports for nodes the injected predicate marks as derived", () => {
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
      derivesPorts: (n) => n.name === "Router",
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
    expect(result.currentJson).not.toContain('"else"');
  });

  it("compares ports by default", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([
        genericNode("a", "Router", { n: 2 }, [branchPort("refund")]),
      ]),
      currentSnapshot: snapshot([
        genericNode("b", "Router", { n: 2 }, [branchPort("else")]),
      ]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UPDATED);
    expect(result.entries[0].description).toBe("Ports changed");
  });

  it("keeps prompt node bodies free of config", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([{ ...node("a", "P"), config: { x: 1 } }]),
      currentSnapshot: snapshot([{ ...node("b", "P"), config: { x: 2 } }]),
    });
    expect(result.entries[0].status).toBe(CHANGE_STATUS.UNCHANGED);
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

describe("per-change list", () => {
  it("lists every change of an updated node, its summary first", () => {
    const previous = snapshot(
      [
        node("a", "P", {
          prompt_template: {
            model: "gpt-4",
            messages: [{ role: "system", content: "old" }],
            temperature: 0.2,
          },
        }),
        node("b", "Q"),
      ],
      [{ source_node_id: "a", target_node_id: "b" }],
    );
    const current = snapshot([
      node("a2", "P", {
        prompt_template: {
          model: "gpt-5",
          messages: [{ role: "system", content: "new" }],
          temperature: 0.7,
        },
      }),
      node("b2", "Q"),
    ]);
    const result = classifySaveChanges({
      previousSnapshot: previous,
      currentSnapshot: current,
    });
    const p = result.entries.find((entry) => entry.name === "P");
    expect(p.changes).toEqual([
      "Prompt instructions changed",
      "Model changed",
      "Model settings changed",
      "Connections changed",
    ]);
    expect(p.description).toBe(p.changes[0]);
    const q = result.entries.find((entry) => entry.name === "Q");
    expect(q.status).toBe(CHANGE_STATUS.REROUTED);
    expect(q.changes).toEqual(["Connections changed"]);
  });

  it("gives created, deleted and unchanged nodes no change list", () => {
    const result = classifySaveChanges({
      previousSnapshot: snapshot([node("a", "Kept"), node("b", "Gone")]),
      currentSnapshot: snapshot([node("a2", "Kept"), node("c", "New")]),
    });
    result.entries.forEach((entry) => expect(entry.changes).toEqual([]));
  });

  it("carries each node's editor type for the row icon", () => {
    const http = {
      ...node("h", "Fetch"),
      prompt_template: undefined,
      node_template_name: "http_request",
      config: { url: "https://example.com" },
    };
    const result = classifySaveChanges({
      previousSnapshot: snapshot([]),
      currentSnapshot: snapshot([
        http,
        { ...node("p", "Prompt"), node_template_name: "llm_prompt" },
        { ...node("s", "Sub"), type: "subgraph", prompt_template: undefined },
      ]),
    });
    const typeOf = (name) =>
      result.entries.find((entry) => entry.name === name).nodeType;
    expect(typeOf("Fetch")).toBe("http_request");
    expect(typeOf("Prompt")).toBe("llm_prompt");
    expect(typeOf("Sub")).toBe("agent");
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
