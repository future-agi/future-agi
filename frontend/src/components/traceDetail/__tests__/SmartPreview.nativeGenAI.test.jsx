import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import SmartPreview from "../SmartPreview";
import captures from "./fixtures/native-anthropic.json";

// Native Anthropic SDK 12.56.0 / 13.3.0 captures as the trace reader returns
// them: input/output columns decoded, `gen_ai.*.messages` attributes as JSON.
const EmptyCard = () => null;
const preview = ({ input, output, attributes = {} }, mode = "markdown") => (
  <SmartPreview
    span={{ id: "native-fixture", observation_type: "llm" }}
    input={input}
    output={output}
    attributes={attributes}
    viewMode={mode}
    ContentCard={EmptyCard}
    AttributesCard={EmptyCard}
    JsonPreviewBlock={EmptyCard}
  />
);
const native = (content, role = "assistant") => ({
  role,
  parts: [{ type: "text", content }],
});
const nativeJson = (content) => JSON.stringify([native(content)]);
const prompt = [{ role: "user", content: "Safe input" }];
const visibleText = (text) =>
  expect(screen.getByText(text, { selector: "p" })).toBeVisible();
// A Markdown code block ends with a newline of its own.
const block = (value) => `${JSON.stringify(value, null, 2)}\n`;
const codeBlocks = (container) =>
  [...container.querySelectorAll("pre code")].map((node) => node.textContent);

describe.each(captures)(
  "unit: native Anthropic $sdkVersion preview",
  (capture) => {
    it.each(["markdown", "chat"])(
      "shows input and response in %s mode",
      (mode) => {
        const { container } = render(preview(capture, mode));
        ["SYSTEM_SENTINEL", "PROMPT_SENTINEL", "RESPONSE_SENTINEL"].forEach(
          visibleText,
        );
        expect(container.textContent).not.toContain('"type":"text"');
      },
    );

    it("renders a serialized output column", () => {
      render(preview({ ...capture, output: JSON.stringify(capture.output) }));
      visibleText("RESPONSE_SENTINEL");
    });
  },
);

describe("unit: SmartPreview native GenAI messages", () => {
  it("selects the chat preview for output-only native observations", () => {
    render(preview({ output: [native("Response only")] }));
    visibleText("Response only");
  });

  it.each([
    ["Plain prompt", "Plain prompt"],
    [{ question: "Plain prompt" }, '{"question":"Plain prompt"}'],
    [false, "false"],
    [0, "0"],
  ])("keeps non-message input %j beside a native response", (input, text) => {
    render(preview({ input, output: [native("Native response")] }));
    visibleText(text);
    visibleText("Native response");
    expect(screen.getByText("user")).toBeVisible();
  });

  it.each(["null", "[]", [], null, ""])(
    "adds no user message for empty input %j beside a native response",
    (input) => {
      render(preview({ input, output: [native("Native response")] }));
      visibleText("Native response");
      expect(screen.queryByText("user")).not.toBeInTheDocument();
    },
  );

  it.each([undefined, ""])(
    "reads unindexed native attributes behind an unset %j output column",
    (output) => {
      render(
        preview({
          output,
          attributes: {
            "gen_ai.output.messages": nativeJson("Attribute reply"),
          },
        }),
      );
      visibleText("Attribute reply");
    },
  );

  it.each([null, [], "[redacted]", false, 0])(
    "does not read the native attribute behind a present %j output column",
    (output) => {
      render(
        preview({
          input: prompt,
          output,
          attributes: {
            "gen_ai.output.messages": nativeJson("PRIVATE_SENTINEL"),
          },
        }),
      );
      visibleText("Safe input");
      expect(screen.queryByText(/PRIVATE_SENTINEL/)).toBeNull();
    },
  );

  it("keeps a plain input as a user card beside attribute output messages", () => {
    render(
      preview({
        input: "Plain prompt",
        attributes: {
          "llm.output_messages.0.message.role": "assistant",
          "llm.output_messages.0.message.content": "Attribute reply",
        },
      }),
    );
    visibleText("Plain prompt");
    visibleText("Attribute reply");
    expect(screen.getByText("user")).toBeVisible();
  });

  it("shows a native tool call as its name and indented arguments", () => {
    const { container } = render(
      preview({
        input: prompt,
        output: [
          {
            role: "assistant",
            parts: [
              { type: "text", content: "Tool response" },
              {
                type: "tool_call",
                id: "tool-1",
                name: "weather",
                arguments: { city: "Oslo", enabled: false },
              },
            ],
          },
        ],
      }),
    );
    visibleText("Tool response");
    expect(screen.getByText("weather", { selector: "strong" })).toBeVisible();
    expect(codeBlocks(container)).toEqual([
      block({ city: "Oslo", enabled: false }),
    ]);
  });

  it("keeps untyped Gemini function-call parts formatted as tool calls", () => {
    render(
      preview({
        input: prompt,
        output: [
          {
            role: "model",
            parts: [{ functionCall: { name: "lookup_weather", args: {} } }],
          },
        ],
      }),
    );
    expect(screen.getByText("Tool call:")).toBeVisible();
    expect(screen.getByText("lookup_weather")).toBeVisible();
  });
});

// Stored columns keep the parts under `content`, repeat a text part's `content`
// as `text`, and hold a single output message as an object. The flattened
// attributes beside them give only the type of a non-text input part.
describe("unit: SmartPreview stored native GenAI messages", () => {
  const response = [{ type: "text", text: "TOOL_RESULT" }];
  const args = { query: "*all* rows", limit: 5 };
  const input = [
    {
      role: "user",
      content: [
        { type: "text", content: "Find the rows", text: "Find the rows" },
      ],
    },
    {
      role: "tool",
      content: [{ type: "tool_call_response", id: "call-1", response }],
    },
  ];
  const output = {
    role: "assistant",
    finish_reason: "tool_call",
    content: [
      { type: "reasoning", content: "A lookup is needed." },
      { type: "tool_call", id: "call-1", name: "lookup", arguments: args },
    ],
  };
  const attributes = {
    "llm.input_messages.0.message.role": "user",
    "llm.input_messages.0.message.content": input[0].content,
    "llm.input_messages.0.message.contents.0.message_content.type": "text",
    "llm.input_messages.0.message.contents.0.message_content.text":
      "Find the rows",
    "llm.input_messages.1.message.role": "tool",
    "llm.input_messages.1.message.content": input[1].content,
    "llm.input_messages.1.message.contents.0.message_content.type":
      "tool_call_response",
    "llm.output_messages.0.message.role": "assistant",
    "llm.output_messages.0.message.content": output.content,
  };

  it.each(["markdown", "chat"])("formats every part in %s mode", (mode) => {
    const { container } = render(preview({ input, output, attributes }, mode));
    ["Find the rows", "A lookup is needed."].forEach(visibleText);
    expect(screen.getByText("lookup", { selector: "strong" })).toBeVisible();
    expect(codeBlocks(container)).toEqual([block(response), block(args)]);
    // Markdown leaves the asterisks of a value alone.
    expect(container.querySelector("em")).toBeNull();
  });

  it("reads a single output message sent as a JSON string", () => {
    const { container } = render(preview({ output: JSON.stringify(output) }));
    visibleText("A lookup is needed.");
    expect(codeBlocks(container)).toEqual([block(args)]);
  });
});
