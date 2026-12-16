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

  it("reads unindexed native attributes when the columns are absent", () => {
    render(
      preview({
        attributes: { "gen_ai.output.messages": nativeJson("Attribute reply") },
      }),
    );
    visibleText("Attribute reply");
  });

  it.each([null, "", [], "[redacted]", false, 0])(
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

  it("keeps non-text native parts visible", () => {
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
    expect(container.textContent).toContain('"city":"Oslo"');
    expect(container.textContent).toContain('"enabled":false');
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
