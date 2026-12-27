import { describe, expect, it } from "vitest";

import {
  MIN_BAR_PCT,
  agentText,
  buildConversation,
  buildTimeline,
  contentPartsText,
  exchangeOf,
  factsOf,
  readableText,
  recordedCall,
  userText,
  type SessionTraceRow,
} from "../sessionModel";

const chat = (...messages: [string, unknown][]) =>
  JSON.stringify(messages.map(([role, content]) => ({ role, content })));

describe("userText", () => {
  it("reads plain text as is", () => {
    expect(userText("hello")).toBe("hello");
  });

  it("takes the last user message of a chat array, not the history", () => {
    const input = chat(
      ["system", "be brief"],
      ["user", "first question"],
      ["assistant", "first answer"],
      ["user", "second question"],
    );
    expect(userText(input)).toBe("second question");
  });

  it("reads a text field of an object", () => {
    expect(userText(JSON.stringify({ query: "find refunds" }))).toBe(
      "find refunds",
    );
  });

  it("reads messages under an object", () => {
    const input = JSON.stringify({
      messages: [{ role: "human", content: "hi" }],
    });
    expect(userText(input)).toBe("hi");
  });

  it("keeps invalid JSON and empty values readable", () => {
    expect(userText("{not json")).toBe("{not json");
    expect(userText(null)).toBe("");
    expect(userText(undefined)).toBe("");
  });

  it("stringifies non-text content of the user message", () => {
    const input = chat(["user", [{ type: "text", text: "look" }]]);
    expect(userText(input)).toBe('[{"type":"text","text":"look"}]');
  });

  it("reads an array without role items as raw text, not as a chat", () => {
    const docs = JSON.stringify(["doc one", "doc two"]);
    expect(userText(docs)).toBe(docs);
    const parts = JSON.stringify([{ type: "text", text: "Refund issued" }]);
    expect(userText(parts)).toBe(parts);
    const wrapped = JSON.stringify({ messages: ["doc one", "doc two"] });
    expect(userText(wrapped)).toBe(wrapped);
  });

  it("reads the parts of a user message with no content, never null", () => {
    const parts = JSON.stringify([
      { role: "user", parts: [{ type: "text", content: "x" }] },
    ]);
    expect(userText(parts)).toBe("x");
    const toolCall = JSON.stringify([
      { role: "user", parts: [{ type: "tool_call", name: "f" }] },
    ]);
    expect(userText(toolCall)).toBe("");
    expect(userText(JSON.stringify([{ role: "user", content: null }]))).toBe(
      "",
    );
  });

  it("reads one user message object by its content or parts", () => {
    const cases: [unknown, string][] = [
      [{ role: "user", content: "where is it?" }, "where is it?"],
      [{ role: "user", parts: [{ type: "text", content: "x" }] }, "x"],
      [{ role: "user", parts: [{ text: "x" }] }, "x"],
      [{ role: "user", content: null }, ""],
      [{ role: "user" }, ""],
      [
        { role: "user", content: [{ type: "text", text: "x" }] },
        '[{"type":"text","text":"x"}]',
      ],
      [{ input: { messages: [] } }, '{"input":{"messages":[]}}'],
    ];
    for (const [value, text] of cases) {
      expect(userText(JSON.stringify(value))).toBe(text);
    }
    expect(userText({ query: "a dict" })).toBe("a dict");
  });

  it("reads a deeply nested array as its text", () => {
    const deep = "[".repeat(5000) + "]".repeat(5000);
    expect(userText(deep)).toBe(deep);
  });
});

const lcMessage = (name: string, content: string) => ({
  lc: 1,
  type: "constructor",
  id: ["langchain", "schema", "messages", name],
  kwargs: { content },
});

// The backend's test_agent_text_never_reads_the_users_side
// (tracer/tests/test_instant_eval_scale.py), case for case, with its JSON
// compact. null: the output as written.
const AGENT_CASES: [string, unknown, string | null][] = [
  ["content-key", { content: "plain reply" }, "plain reply"],
  ["nested-agent-field", { input: "Q", output: { answer: "A" } }, "A"],
  [
    "nested-chat",
    { input: "Q", output: [{ role: "assistant", content: "A" }] },
    "A",
  ],
  [
    "nested-user-message",
    { input: "Q", output: { role: "user", content: "Q" } },
    "",
  ],
  ["question-dropped-from-raw", { input: "Q", foo: 1 }, '{"foo":1}'],
  [
    "query-dropped-nested-raw",
    { query: "Q", result: { score: 1 } },
    '{"score":1}',
  ],
  ["single-agent-message", { role: "assistant", content: "A" }, "A"],
  ["single-user-message", { role: "user", content: "Q" }, ""],
  ["single-user-message-parts", { role: "user", parts: [{ text: "Q" }] }, ""],
  ["single-langchain-ai", { type: "ai", content: "A" }, "A"],
  ["single-langchain-human", { type: "human", content: "Q" }, ""],
  ["single-constructor-ai", lcMessage("AIMessage", "A"), "A"],
  ["single-constructor-human", lcMessage("HumanMessage", "Q"), ""],
  [
    "non-message-constructor",
    {
      lc: 1,
      type: "constructor",
      id: ["langchain", "schema", "document", "Document"],
      kwargs: { page_content: "doc", type: "Document" },
    },
    null,
  ],
  [
    "messages-key-is-not-a-single-message",
    { messages: ["doc"], role: "user" },
    null,
  ],
  [
    "nested-array-item-reply",
    { input: "Q", output: [{ input: "Q", output: "A" }] },
    "A",
  ],
  ["top-level-array-item-reply", [{ input: "Q", output: "A" }], "A"],
  [
    "array-last-item-that-reads",
    [
      { input: "Q", output: "A" },
      { input: "Q", score: 1 },
    ],
    "A",
  ],
  [
    "array-item-user-message",
    [{ input: "Q", output: { role: "user", content: "Q" } }],
    "",
  ],
  [
    "query-dropped-at-every-depth",
    { input: "Q", result: { score: 1, request: { query: "Q" } } },
    '{"score":1,"request":{}}',
  ],
  ["array-raw-question-dropped", [{ input: "Q", score: 1 }], '[{"score":1}]'],
  [
    "raw-keeps-non-ascii",
    { input: "Q", result: { note: "café" } },
    '{"note":"café"}',
  ],
  [
    "responses-api-shape",
    {
      text: { format: { type: "text" } },
      output: [{ role: "assistant", content: "Hi" }],
    },
    "Hi",
  ],
  [
    "empty-content-then-nested-field",
    { content: "", output: { answer: "A" } },
    "A",
  ],
  ["agent-message-text-field", { role: "assistant", text: "A" }, "A"],
  ["agent-message-output-field", { role: "assistant", output: "A" }, "A"],
  [
    "agent-message-empty-content-then-text",
    { role: "assistant", content: "", text: "A" },
    "A",
  ],
  ["agent-message-null-content", { role: "assistant", content: null }, ""],
  ["user-message-text-field", { role: "user", text: "Q" }, ""],
  ["question-only", { input: "Q" }, ""],
  ["question-and-null-output", { input: "Q", output: null }, ""],
  [
    "question-and-nulls-only",
    { input: "Q", output: { query: "Q" }, score: null },
    "",
  ],
  ["capitalised-agent-role", { role: "Assistant", content: "A" }, "A"],
  ["upper-case-agent-role", { role: "ASSISTANT", content: "A" }, "A"],
  ["unknown-role-agent-field", { role: "Researcher", output: "A" }, "A"],
  ["unknown-role-message-field", { role: "CHATBOT", message: "Hi" }, "Hi"],
  ["unknown-role-raw", { id: 7, name: "Ada", role: "admin" }, null],
  [
    "record-with-capitalised-user-role-raw",
    { id: 7, name: "Ada", role: "User" },
    null,
  ],
  [
    "record-with-capitalised-agent-role-raw",
    { name: "Ann", role: "Agent", team: "Support" },
    null,
  ],
  [
    "unknown-role-nested-raw",
    { result: { id: 7, name: "Ada", role: "admin" } },
    null,
  ],
  [
    "unknown-role-nested-beside-question",
    { input: "Q", output: { name: "Ada", role: "admin" } },
    '{"name":"Ada","role":"admin"}',
  ],
  ["single-system-message", { role: "system", content: "S" }, ""],
  ["single-tool-message", { role: "tool", content: "T" }, ""],
  [
    "responses-no-assistant-item-raw",
    {
      text: { format: { type: "text" } },
      output: [{ type: "function_call", name: "f", arguments: "{}" }],
    },
    null,
  ],
  [
    "responses-empty-output-raw",
    { text: { format: { type: "text" } }, output: [] },
    null,
  ],
  [
    "agent-field-and-sibling-raw",
    { result: { rows: [1] }, explanation: "Top customers" },
    null,
  ],
  [
    "question-dropped-siblings-kept",
    { input: "Q", result: { score: 1 }, error: "timeout" },
    '{"result":{"score":1},"error":"timeout"}',
  ],
  [
    "responses-no-assistant-item-question-dropped",
    {
      query: "Q",
      output: [{ type: "function_call", name: "f" }],
      text: { format: { type: "text" } },
    },
    '{"output":[{"type":"function_call","name":"f"}],' +
      '"text":{"format":{"type":"text"}}}',
  ],
];

describe("agentText, as the backend reads it", () => {
  it.each(AGENT_CASES)("%s", (_name, value, reply) => {
    const raw = JSON.stringify(value);
    const found = agentText(raw);
    expect(found).toBe(reply ?? raw);
    expect(found).not.toContain("Q");
  });

  it("follows nested fields down a wide, deep output", () => {
    // The backend's test_agent_text_follows_nested_fields_in_one_pass: an
    // agent field is followed while it is the only one holding a value, and
    // which parts hold a value is worked out once per output.
    const innermost = [1, ...Array.from({ length: 200 }, () => null)];
    let node: unknown = innermost;
    for (let level = 0; level < 60; level += 1) {
      node = { result: node, score: null };
    }
    const output = JSON.stringify({ input: "Q", result: node });
    const reply = agentText(output);
    expect(reply).toBe(JSON.stringify(innermost));
    // Without the user's question the output is shown as written.
    const plain = JSON.stringify({ result: node });
    expect(agentText(plain)).toBe(plain);
  });

  it("reads a deeply nested array as its text", () => {
    const deep = "[".repeat(5000) + "]".repeat(5000);
    expect(agentText(deep)).toBe(deep);
  });

  it("never shows the question of a deeply nested output", () => {
    // The backend shows an output nested past its parser's depth limit as its
    // raw text; here such an output parses, and with no value outside the
    // question it reads as nothing.
    const depth = 1500;
    const nested = '{"result":'.repeat(depth);
    const asked = `{"input":"Q","result":${nested}{}${"}".repeat(depth)}}`;
    expect(agentText(asked)).toBe("");
  });
});

describe("agentText", () => {
  it("takes the last agent message, so a trace adds only its reply", () => {
    const output = chat(
      ["user", "q"],
      ["assistant", "draft"],
      ["tool", "result"],
      ["assistant", "final answer"],
    );
    expect(agentText(output)).toBe("final answer");
  });

  it("is empty when a chat array holds no agent message", () => {
    expect(agentText(chat(["user", "only the question"]))).toBe("");
  });

  it("falls back to a text field for an object without messages", () => {
    expect(agentText(JSON.stringify({ output: "done" }))).toBe("done");
  });

  it("reads plain text as is", () => {
    expect(agentText("Sure, here it is.")).toBe("Sure, here it is.");
  });

  it("reads the agent's field of an object, never the user's question", () => {
    expect(agentText(JSON.stringify({ input: "Q", answer: "A" }))).toBe("A");
    expect(agentText(JSON.stringify({ query: "Q", result: "R" }))).toBe("R");
    expect(agentText(JSON.stringify({ input: "Q", response: "S" }))).toBe("S");
  });

  it("drops the user's question from the raw text of an object", () => {
    const output = JSON.stringify({ input: "Q", query: "q", score: 1 });
    expect(agentText(output)).toBe('{"score":1}');
    expect(agentText(JSON.stringify({ input: "Q", foo: 1 }))).toBe('{"foo":1}');
  });

  it("keeps the raw text of an object without the user's question", () => {
    const output = JSON.stringify({ score: 1, tags: ["a"] });
    expect(agentText(output)).toBe(output);
  });

  it("is empty for no output", () => {
    expect(agentText(null)).toBe("");
    expect(agentText(undefined)).toBe("");
  });

  it("follows an agent field that holds an object or a list", () => {
    expect(
      agentText(JSON.stringify({ input: "Q", output: { answer: "A" } })),
    ).toBe("A");
    expect(
      agentText(
        JSON.stringify({
          input: "Q",
          output: [{ role: "assistant", content: "A" }],
        }),
      ),
    ).toBe("A");
    expect(
      agentText(
        JSON.stringify({ input: "Q", output: { role: "user", content: "Q" } }),
      ),
    ).toBe("");
  });

  it("prefers a string agent field to a nested one", () => {
    const output = JSON.stringify({
      output: { answer: "nested" },
      result: "flat",
    });
    expect(agentText(output)).toBe("flat");
  });

  it("reads a nested field with no reply as JSON, minus the question", () => {
    const output = JSON.stringify({ query: "Q", result: { score: 1 } });
    expect(agentText(output)).toBe('{"score":1}');
    const inner = JSON.stringify({ output: { input: "Q", score: 2 } });
    expect(agentText(inner)).toBe('{"score":2}');
  });

  it("reads one message object as the whole output by its role", () => {
    expect(agentText(JSON.stringify({ role: "assistant", content: "A" }))).toBe(
      "A",
    );
    expect(agentText(JSON.stringify({ role: "user", content: "Q" }))).toBe("");
    expect(
      agentText(JSON.stringify({ role: "user", parts: [{ text: "Q" }] })),
    ).toBe("");
  });

  it("reads one typed LangChain message by its type", () => {
    expect(agentText(JSON.stringify({ type: "ai", content: "A" }))).toBe("A");
    expect(agentText(JSON.stringify({ type: "human", content: "Q" }))).toBe("");
  });

  it("reads one constructor object by its class", () => {
    const constructed = (name: string, content: string) =>
      JSON.stringify({
        lc: 1,
        type: "constructor",
        id: ["langchain", "schema", "messages", name],
        kwargs: { content },
      });
    expect(agentText(constructed("AIMessage", "A"))).toBe("A");
    expect(agentText(constructed("HumanMessage", "Q"))).toBe("");
  });

  it("reads a constructor object that is not a message as raw text", () => {
    const output = JSON.stringify({
      lc: 1,
      type: "constructor",
      id: ["langchain", "schema", "document", "Document"],
      kwargs: { page_content: "doc", type: "Document" },
    });
    expect(agentText(output)).toBe(output);
  });

  it("never takes a role or class that is not a string", () => {
    const typed = JSON.stringify({
      lc: 1,
      type: "constructor",
      id: ["langchain", "schema", "messages", "Thing"],
      kwargs: { type: ["ai"], content: "X" },
    });
    // A chat whose only messages have no usable role holds no agent message.
    const classed = JSON.stringify([
      {
        lc: 1,
        type: "constructor",
        id: [["AIMessage"]],
        kwargs: { content: "X" },
      },
      { role: ["assistant"], content: "Y" },
    ]);
    expect(agentText(typed)).toBe(typed);
    expect(agentText(classed)).toBe("");
  });

  it("does not read an object with a messages key as one message", () => {
    const output = JSON.stringify({ messages: ["doc"], role: "user" });
    expect(agentText(output)).toBe(output);
  });

  it("reads an array without role items as raw text", () => {
    const docs = JSON.stringify(["doc one", "doc two"]);
    expect(agentText(docs)).toBe(docs);
    const parts = JSON.stringify([{ type: "text", text: "Refund issued" }]);
    expect(agentText(parts)).toBe(parts);
    const wrapped = JSON.stringify({ messages: ["doc one", "doc two"] });
    expect(agentText(wrapped)).toBe(wrapped);
  });

  it("reads a typed LangChain chat, the last ai message winning", () => {
    const output = JSON.stringify([
      { type: "human", content: "q" },
      { type: "ai", content: "draft" },
      { type: "ai", content: "final answer" },
    ]);
    expect(agentText(output)).toBe("final answer");
  });

  it("reads a chunk class name as its base role", () => {
    const output = JSON.stringify([
      { type: "HumanMessage", content: "q" },
      { type: "AIMessageChunk", content: "streamed reply" },
    ]);
    expect(agentText(output)).toBe("streamed reply");
  });

  it("reads an array of constructor objects", () => {
    const output = JSON.stringify([
      {
        lc: 1,
        type: "constructor",
        id: ["langchain", "schema", "messages", "HumanMessage"],
        kwargs: { content: "q" },
      },
      {
        lc: 1,
        type: "constructor",
        id: ["langchain", "schema", "messages", "AIMessage"],
        kwargs: { content: "constructed reply" },
      },
    ]);
    expect(agentText(output)).toBe("constructed reply");
  });

  it("reads constructor objects under a messages object", () => {
    const output = JSON.stringify({
      messages: [
        {
          lc: 1,
          type: "constructor",
          id: ["langchain_core", "messages", "ai", "AIMessage"],
          kwargs: { type: "ai", content: "graph reply" },
        },
      ],
    });
    expect(agentText(output)).toBe("graph reply");
  });

  it("reads a ChatMessage's role from kwargs.role", () => {
    const message = (role: string, content: string) => ({
      lc: 1,
      type: "constructor",
      id: ["langchain", "schema", "messages", "ChatMessage"],
      kwargs: { role, content },
    });
    expect(
      agentText(
        JSON.stringify([message("user", "q"), message("assistant", "a")]),
      ),
    ).toBe("a");
    expect(agentText(JSON.stringify([message("user", "q")]))).toBe("");
  });

  it("is empty for a typed list with no agent message", () => {
    const output = JSON.stringify([{ type: "human", content: "only q" }]);
    expect(agentText(output)).toBe("");
  });

  it("keeps role-based chats unchanged beside typed ones", () => {
    const output = JSON.stringify([
      { role: "user", content: "q" },
      { role: "assistant", content: "role reply" },
      { type: "human", content: "later q" },
    ]);
    expect(agentText(output)).toBe("role reply");
  });

  it("reads the text parts of an OTel message with no content", () => {
    const output = JSON.stringify([
      {
        role: "assistant",
        parts: [
          { type: "text", content: "Hello" },
          { type: "text", content: "there" },
        ],
      },
    ]);
    expect(agentText(output)).toBe("Hello there");
  });

  it("reads the text parts of a Gemini message with null content", () => {
    const output = JSON.stringify([
      {
        role: "model",
        content: null,
        parts: [{ text: "Gemini" }, { text: "reply" }],
      },
    ]);
    expect(agentText(output)).toBe("Gemini reply");
  });

  it("reads a part that ingest parsed into an object or a number as JSON", () => {
    const objectPart = JSON.stringify([
      {
        role: "assistant",
        parts: [{ type: "text", content: { refund_days: 14 } }],
      },
    ]);
    const numberPart = JSON.stringify([
      { role: "model", parts: [{ text: 42 }] },
    ]);
    expect(agentText(objectPart)).toBe('{"refund_days":14}');
    expect(agentText(numberPart)).toBe("42");
  });

  it("reads the parts of the assistant after a user message", () => {
    const output = JSON.stringify([
      { role: "user", content: "q" },
      { role: "assistant", parts: [{ type: "text", content: "answer" }] },
    ]);
    expect(agentText(output)).toBe("answer");
  });

  it("reads an assistant holding only tool calls as empty", () => {
    const output = JSON.stringify([
      { role: "user", content: "q" },
      {
        role: "assistant",
        parts: [{ type: "tool_call", name: "lookup", arguments: {} }],
      },
    ]);
    expect(agentText(output)).toBe("");
  });

  it("reads a text field of an object whose messages hold no agent", () => {
    const output = JSON.stringify({
      messages: [{ role: "user", content: "q" }],
      output: "the reply",
    });
    expect(agentText(output)).toBe("the reply");
    const answered = JSON.stringify({
      messages: [{ role: "user", content: "q" }],
      answer: "an answer",
    });
    expect(agentText(answered)).toBe("an answer");
    const bare = JSON.stringify({ messages: [{ role: "user", content: "q" }] });
    expect(agentText(bare)).toBe("");
  });

  it("is empty for a top-level array with only a user message", () => {
    expect(agentText(JSON.stringify([{ role: "user", content: "q" }]))).toBe(
      "",
    );
  });
});

describe("readableText", () => {
  it("replaces media and long binary runs", () => {
    const uri = `data:image/png;base64,${"A".repeat(40)}`;
    expect(readableText(`see ${uri} and ${"Q".repeat(250)} end`)).toBe(
      "see [media] and [binary data] end",
    );
  });
});

const row = (
  id: string,
  input: unknown,
  output: unknown,
  start: string | null,
  latency: number | null = 1000,
): SessionTraceRow => ({
  trace_id: id,
  input,
  output,
  system_metrics: { start_time: start, total_latency_ms: latency },
});

describe("buildConversation", () => {
  it("reads traces in order as user then agent turns", () => {
    const turns = buildConversation([
      row("t1", "hi", "hello", "2026-12-01T10:00:00Z"),
      row(
        "t2",
        chat(["user", "hi"], ["assistant", "hello"], ["user", "bye"]),
        "ciao",
        "2026-12-01T10:01:00Z",
      ),
    ]);
    expect(turns.map((t) => [t.traceId, t.role, t.text, t.traceIndex])).toEqual(
      [
        ["t1", "user", "hi", 0],
        ["t1", "agent", "hello", 0],
        ["t2", "user", "bye", 1],
        ["t2", "agent", "ciao", 1],
      ],
    );
    expect(turns[2].key).toBe("t2:user");
    expect(turns[2].startedAt).toBe("2026-12-01T10:01:00Z");
  });

  it("skips empty sides without dropping the trace", () => {
    const turns = buildConversation([row("t1", "", "only output", null)]);
    expect(turns).toHaveLength(1);
    expect(turns[0]).toMatchObject({
      role: "agent",
      traceIndex: 0,
      startedAt: null,
    });
  });

  it("keeps the Agent turn when the output is an array without roles", () => {
    const parts = JSON.stringify([{ type: "text", text: "Refund issued" }]);
    const other = JSON.stringify([{ kind: "note", body: "Refund issued" }]);
    const turns = buildConversation([
      row("t1", "refund?", parts, null),
      row("t2", "refund?", other, null),
    ]);
    expect(turns.map((t) => [t.role, t.text])).toEqual([
      ["user", "refund?"],
      ["agent", "Refund issued"],
      ["user", "refund?"],
      ["agent", other],
    ]);
  });

  it("never shows the user's question as the Agent turn", () => {
    const turns = buildConversation([
      row("t1", "Q", JSON.stringify({ input: "Q", answer: "A" }), null),
    ]);
    expect(turns.map((t) => [t.role, t.text])).toEqual([
      ["user", "Q"],
      ["agent", "A"],
    ]);
  });
});

describe("buildTimeline", () => {
  it("places traces by start and latency across the session", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 1000),
      row("b", "", "", "2026-12-01T10:00:03Z", 1000),
    ]);
    expect(timeline.lanes).toBe(1);
    expect(timeline.omitted).toBe(0);
    const [a, b] = timeline.bars;
    expect(a).toMatchObject({
      traceId: "a",
      traceIndex: 0,
      lane: 0,
      leftPct: 0,
      widthPct: 25,
    });
    expect(b).toMatchObject({
      traceId: "b",
      traceIndex: 1,
      lane: 0,
      leftPct: 75,
      widthPct: 25,
    });
  });

  it("packs overlapping traces into separate lanes", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 4000),
      row("b", "", "", "2026-12-01T10:00:01Z", 1000),
      row("c", "", "", "2026-12-01T10:00:05Z", 1000),
    ]);
    expect(timeline.lanes).toBe(2);
    expect(timeline.bars.map((bar) => [bar.traceId, bar.lane])).toEqual([
      ["a", 0],
      ["b", 1],
      ["c", 0],
    ]);
  });

  it("keeps a fast trace visible and omits traces without a start", () => {
    const timeline = buildTimeline([
      row("long", "", "", "2026-12-01T10:00:00Z", 1_000_000),
      row("fast", "", "", "2026-12-01T10:00:10Z", 1),
      row("unknown", "", "", null),
      row("bad", "", "", "not a date"),
    ]);
    expect(timeline.omitted).toBe(2);
    const fast = timeline.bars.find((bar) => bar.traceId === "fast");
    expect(fast?.widthPct).toBeGreaterThanOrEqual(MIN_BAR_PCT);
  });

  it("keeps the last trace visible when its latency is null", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 1000),
      row("b", "", "", "2026-12-01T10:00:05Z", null),
    ]);
    const [a, b] = timeline.bars;
    expect(a.latencyMs).toBe(1000);
    expect(b.latencyMs).toBeNull();
    expect(b.widthPct).toBeGreaterThanOrEqual(MIN_BAR_PCT);
    expect(b.leftPct).toBeLessThanOrEqual(100 - b.widthPct);
    expect(b.leftPct).toBeGreaterThan(0);
  });

  it("reads a missing latency as null, not 0", () => {
    const timeline = buildTimeline([
      {
        trace_id: "a",
        system_metrics: { start_time: "2026-12-01T10:00:00Z" },
      },
      row("b", "", "", "2026-12-01T10:00:01Z", 0),
    ]);
    expect(timeline.bars.map((bar) => bar.latencyMs)).toEqual([null, 0]);
    for (const bar of timeline.bars) {
      expect(bar.widthPct).toBeGreaterThanOrEqual(MIN_BAR_PCT);
      expect(bar.leftPct).toBeLessThanOrEqual(100 - bar.widthPct);
    }
  });

  it("keeps a tiny latency at the session's end visible", () => {
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 10_000),
      row("b", "", "", "2026-12-01T10:00:10Z", 1),
    ]);
    const b = timeline.bars[1];
    expect(b.widthPct).toBeGreaterThanOrEqual(MIN_BAR_PCT);
    expect(b.leftPct).toBeGreaterThanOrEqual(0);
    expect(b.leftPct).toBeLessThanOrEqual(100 - b.widthPct);
  });

  it("packs lanes by the clamped left of a bar", () => {
    // b's bar is pulled left onto a's, so it takes its own lane.
    const timeline = buildTimeline([
      row("a", "", "", "2026-12-01T10:00:00Z", 10_000),
      row("b", "", "", "2026-12-01T10:00:10Z", null),
    ]);
    expect(timeline.lanes).toBe(2);
    expect(timeline.bars.map((bar) => bar.lane)).toEqual([0, 1]);
  });

  it("is empty for no timed traces", () => {
    expect(buildTimeline([])).toEqual({ bars: [], lanes: 0, omitted: 0 });
  });
});

describe("contentPartsText", () => {
  it("reads a list of parts as its words, with a sign for what is no text", () => {
    const parts = JSON.stringify([
      { type: "text", text: "What is this?" },
      { type: "image_url", image_url: { url: "https://example.com/a.png" } },
    ]);
    expect(contentPartsText(parts)).toBe("What is this? [image]");
  });

  it.each([
    ["plain text", "just words"],
    ["an empty list", "[]"],
    ["a list that holds something else", '[{"type":"text","text":"a"},7]'],
    ["a list of other objects", '[{"id":1}]'],
  ])("leaves %s as it was written", (_name, text) => {
    expect(contentPartsText(text)).toBeNull();
  });
});

describe("recordedCall", () => {
  const call = (...said: unknown[]) => JSON.stringify({ transcript: said });

  it("reads what was said and what the tools did, each in its place", () => {
    const messages = recordedCall(
      call(
        { role: "agent", message: "Hello,  how can I help?" },
        { role: "user", message: "Where is my order?" },
        {
          role: "agent",
          message: null,
          tool_calls: [
            {
              request_id: "r1",
              tool_name: "find_order",
              params_as_json: '{"id":7}',
            },
          ],
        },
        {
          role: "agent",
          message: "On its way.",
          tool_results: [
            {
              request_id: "r1",
              is_error: true,
              result_value: "",
              raw_error_message: "No such order",
            },
          ],
        },
      ),
      "",
    );
    expect(messages).toEqual([
      { role: "agent", text: "Hello, how can I help?" },
      { role: "user", text: "Where is my order?" },
      {
        role: "tool",
        text: "No such order",
        tool: {
          name: "find_order",
          kind: "tool",
          failed: true,
          input: '{"id":7}',
          result: "",
          error: "No such order",
        },
      },
      { role: "agent", text: "On its way." },
    ]);
  });

  it.each([
    ["a trace that was given a transcript to work on", "It was about an order"],
    ["the same with an output of its own shape", '{"summary":"An order"}'],
  ])("is not %s", (_name, output) => {
    expect(
      recordedCall(call({ role: "user", message: "Hi" }), output),
    ).toBeNull();
  });

  it.each([
    ["another key beside the transcript", '{"transcript":[],"id":1}'],
    [
      "messages that keep their words elsewhere",
      '{"transcript":[{"role":"user","text":"Hi"}]}',
    ],
    ["no messages", '{"transcript":[]}'],
    ["broken JSON", '{"transcript":[{"role":"user"'],
  ])("is not %s", (_name, input) => {
    expect(recordedCall(input, "")).toBeNull();
  });
});

describe("exchangeOf", () => {
  it("says null for what was not recorded, never 0 and never none", () => {
    expect(
      exchangeOf(
        {
          trace_id: "t1",
          input: "Hi",
          output: "Hello",
          system_metrics: {
            start_time: null,
            total_latency_ms: 0,
            total_cost: 0,
            total_tokens: null,
            user_id: "",
          },
        },
        4,
      ),
    ).toEqual({
      traceId: "t1",
      index: 4,
      startedAt: null,
      latencyMs: null,
      cost: null,
      tokens: null,
      userId: null,
      evals: [],
      unavailable: [],
      toolCount: null,
      failedToolCount: null,
      failedTools: [],
      failure: null,
      messages: [
        { role: "user", text: "Hi" },
        { role: "agent", text: "Hello" },
      ],
    });
  });

  it("takes over what the query says of the run and its tools", () => {
    const turn = exchangeOf(
      {
        trace_id: "t1",
        input: "Hi",
        output: "",
        content_unavailable: ["output"],
        system_metrics: { total_cost: 0.5, total_tokens: 12, user_id: 42 },
        tool_count: 3,
        failed_tool_count: 1,
        failed_tools: ["find_order"],
        run_failed: true,
      },
      0,
    );
    expect(turn).toMatchObject({
      cost: 0.5,
      tokens: 12,
      userId: "42",
      unavailable: ["output"],
      toolCount: 3,
      failedToolCount: 1,
      failedTools: ["find_order"],
      failure: "",
    });
  });

  it("counts the tools of a recorded call by its own messages", () => {
    const turn = exchangeOf(
      {
        trace_id: "t1",
        input: JSON.stringify({
          transcript: [
            {
              role: "agent",
              message: "One moment.",
              tool_calls: [{ request_id: "r1", tool_name: "find_order" }],
              tool_results: [
                { request_id: "r1", is_error: true, result_value: "gone" },
              ],
            },
          ],
        }),
        output: "",
        tool_count: 0,
        failed_tool_count: 0,
      },
      0,
    );
    expect(turn).toMatchObject({
      toolCount: 1,
      failedToolCount: 1,
      failedTools: ["find_order"],
    });
  });
});

describe("factsOf", () => {
  it("reads a session of the list and one of the session query alike", () => {
    const shared = {
      start_time: "2026-12-01T10:00:00Z",
      duration: 12,
      total_cost: 0,
      total_tokens: 40,
      user_id: "u1",
    };
    const facts = {
      startedAt: "2026-12-01T10:00:00Z",
      durationMs: 12_000,
      traces: 3,
      cost: null,
      tokens: 40,
      userId: "u1",
      observed: false,
    };
    expect(factsOf({ ...shared, total_traces: 3 })).toEqual(facts);
    expect(factsOf({ ...shared, total_traces_count: 3 })).toEqual(facts);
    expect(factsOf(null)).toBeNull();
  });
});
