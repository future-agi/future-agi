/* eslint-disable react/prop-types */
import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import SmartPreview from "../SmartPreview";

const EmptyCard = () => null;
const input = JSON.stringify([
  { role: "user", content: "Independent review prompt" },
]);
function view(mode, attributes = {}, output) {
  return (
    <SmartPreview
      span={{ id: "review-fixture", observation_type: "LLM" }}
      input={input}
      output={output}
      attributes={attributes}
      viewMode={mode}
      ContentCard={EmptyCard}
      AttributesCard={EmptyCard}
      JsonPreviewBlock={EmptyCard}
    />
  );
}
describe.each(["chat", "markdown"])(
  "unit: independent %s telemetry robustness",
  (mode) => {
    it.each(["__proto__", "constructor", "toString", "prototype"])(
      "later attribute role %s cannot crash",
      (role) => {
        const attributes = {
          "llm.output_messages.0.message.role": "assistant",
          "llm.output_messages.0.message.content": "First normal reply",
          "llm.output_messages.1.message.role": role,
          "llm.output_messages.1.message.content": "Second unusual reply",
        };
        expect(() => render(view(mode, attributes))).not.toThrow();
        expect(screen.getByText("Independent review prompt")).toBeVisible();
      },
    );
    it.each(["__proto__", "constructor"])(
      "raw message array role %s cannot crash",
      (role) => {
        const output = JSON.stringify([{ role, content: "Unusual raw reply" }]);
        expect(() => render(view(mode, {}, output))).not.toThrow();
        expect(screen.getByText("Independent review prompt")).toBeVisible();
      },
    );
    it.each([
      ["object text", [{ text: { notText: true } }]],
      [
        "nested text with non-callable toString",
        [{ text: { text: { toString: 42 } } }],
      ],
      ["numeric text", [{ type: "text", text: 42 }]],
      ["null and scalars", [null, 0, false, { foo: "bar" }]],
    ])("raw blocks with %s cannot crash", (_label, output) => {
      expect(() =>
        render(view(mode, {}, JSON.stringify(output))),
      ).not.toThrow();
      expect(screen.getByText("Independent review prompt")).toBeVisible();
    });
  },
);

const ContentCardStub = ({ title, content }) => (
  <section aria-label={title}>
    <span>{title}</span>
    <div>
      {typeof content === "string" ? content : JSON.stringify(content)}
    </div>
  </section>
);

function renderSpanPreview(observationType, spanInput, spanOutput) {
  return render(
    <SmartPreview
      span={{ id: "span-preview-fixture", observation_type: observationType }}
      input={spanInput}
      output={spanOutput}
      attributes={{}}
      viewMode="markdown"
      ContentCard={ContentCardStub}
      AttributesCard={EmptyCard}
      JsonPreviewBlock={EmptyCard}
    />,
  );
}

describe("AgentPreview and RetrieverPreview non-string payload guards", () => {
  it.each([
    ["chain", '{"query":"hi","model":{"name":"gpt-4o","temperature":0}}'],
    ["agent", '{"query":"hi","model":{"name":"gpt-4o","temperature":0}}'],
    ["chain", { query: "hi", model: { name: "gpt-4o", temperature: 0 } }],
    ["agent", { query: "hi", model: { name: "gpt-4o", temperature: 0 } }],
  ])(
    "renders %s span with object model without crashing",
    (observationType, spanInput) => {
      expect(() =>
        renderSpanPreview(observationType, spanInput, null),
      ).not.toThrow();
      const userCard = screen.getByRole("region", { name: "User Message" });
      expect(within(userCard).getByText("hi")).toBeVisible();
      expect(screen.queryByText(/^Model:/)).toBeNull();
    },
  );

  it("renders string model on agent span", () => {
    renderSpanPreview("agent", { query: "hi", model: "gpt-4o" }, null);
    expect(screen.getByText("Model: gpt-4o")).toBeVisible();
  });

  it("omits non-string model in Gemini ADK input", () => {
    renderSpanPreview(
      "agent",
      {
        model: { name: "x" },
        contents: [{ role: "user", parts: [{ text: "hi" }] }],
      },
      null,
    );
    expect(screen.queryByText(/^Model:/)).toBeNull();
  });

  it("handles literal null input string without crashing", () => {
    expect(() => renderSpanPreview("agent", "null", null)).not.toThrow();
  });

  it("handles null entries in Gemini ADK contents and parts", () => {
    expect(() =>
      renderSpanPreview(
        "agent",
        { contents: [null, { role: "user", parts: [null, { text: "hi" }] }] },
        null,
      ),
    ).not.toThrow();
    const userCard = screen.getByRole("region", { name: "User Message" });
    expect(within(userCard).getByText("hi")).toBeVisible();
  });

  it.each(["hi", { text: "hi" }])(
    "handles non-array Gemini ADK parts (%j) without crashing",
    (parts) => {
      expect(() =>
        renderSpanPreview(
          "agent",
          { contents: [{ role: "user", parts }] },
          null,
        ),
      ).not.toThrow();
      expect(screen.queryByRole("region", { name: "User Message" })).toBeNull();
    },
  );

  it("handles null entry in OpenAI messages array input", () => {
    expect(() =>
      renderSpanPreview(
        "agent",
        '[{"role":"system","content":"s"},null,{"role":"user","content":"hi"}]',
        null,
      ),
    ).not.toThrow();
    const userCard = screen.getByRole("region", { name: "User Message" });
    expect(within(userCard).getByText("hi")).toBeVisible();
  });

  it("handles literal null output string without crashing", () => {
    expect(() => renderSpanPreview("agent", null, "null")).not.toThrow();
  });

  it.each([
    { content: { parts: [null, { text: "done" }] } },
    JSON.stringify({ content: { parts: [null, { text: "done" }] } }),
  ])("handles null part in agent output", (spanOutput) => {
    expect(() => renderSpanPreview("agent", null, spanOutput)).not.toThrow();
    const outputCard = screen.getByRole("region", { name: "Output" });
    expect(within(outputCard).getByText("done")).toBeVisible();
  });

  it.each([
    { content: { parts: "x" } },
    '{"content":{"parts":"x"}}',
  ])("falls back to raw output when output content.parts is not an array", (spanOutput) => {
    expect(() => renderSpanPreview("agent", null, spanOutput)).not.toThrow();
    const outputCard = screen.getByRole("region", { name: "Output" });
    expect(
      within(outputCard).getByText('{"content":{"parts":"x"}}'),
    ).toBeVisible();
  });

  it("renders retriever document with object content and numeric score", () => {
    expect(() =>
      renderSpanPreview(
        "retriever",
        null,
        '[{"content":{"text":"a"},"score":0.9}]',
      ),
    ).not.toThrow();
    expect(screen.getByText("Score: 0.900")).toBeVisible();
    expect(screen.getByText('{"text":"a"}')).toBeVisible();
  });

  it("handles retriever docs with object score, null entry, and primitive string", () => {
    expect(() =>
      renderSpanPreview(
        "retriever",
        null,
        '[{"content":"doc a","score":{"v":1}}, null, "raw"]',
      ),
    ).not.toThrow();
    expect(screen.getByText("Retrieved Documents (3)")).toBeVisible();
    expect(screen.getByText("doc a")).toBeVisible();
    expect(screen.getByText("raw")).toBeVisible();
    expect(screen.queryByText(/^Score:/)).toBeNull();
  });

  it("renders numeric retriever content as text", () => {
    renderSpanPreview("retriever", null, '[{"content":42}]');
    expect(screen.getByText("42")).toBeVisible();
  });

  it("falls back to full doc JSON when page_content is empty", () => {
    renderSpanPreview("retriever", null, '[{"page_content":"","id":1}]');
    expect(screen.getByText('{"page_content":"","id":1}')).toBeVisible();
  });
});
