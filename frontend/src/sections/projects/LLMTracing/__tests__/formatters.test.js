import { describe, it, expect } from "vitest";
import {
  formatLatency,
  formatCost,
  formatTokenCount,
  getLlmReplyText,
  getLlmPromptText,
} from "../formatters";

describe("formatLatency", () => {
  it("returns '-' for null", () => {
    expect(formatLatency(null)).toBe("-");
  });

  it("returns '-' for undefined", () => {
    expect(formatLatency(undefined)).toBe("-");
  });

  it("returns '-' for NaN", () => {
    expect(formatLatency(NaN)).toBe("-");
  });

  it("formats 0ms", () => {
    expect(formatLatency(0)).toBe("0ms");
  });

  it("formats sub-second values in ms", () => {
    expect(formatLatency(500)).toBe("500ms");
    expect(formatLatency(1)).toBe("1ms");
    expect(formatLatency(999)).toBe("999ms");
  });

  it("formats seconds with one decimal", () => {
    expect(formatLatency(1000)).toBe("1.0s");
    expect(formatLatency(1500)).toBe("1.5s");
    expect(formatLatency(59999)).toBe("60.0s");
  });

  it("formats minutes and seconds", () => {
    expect(formatLatency(60000)).toBe("1m");
    expect(formatLatency(65000)).toBe("1m 5s");
    expect(formatLatency(125000)).toBe("2m 5s");
  });

  it("carries rounded seconds into the minute instead of showing 60s", () => {
    expect(formatLatency(119600)).toBe("2m");
    expect(formatLatency(179500)).toBe("3m");
  });

  it("formats multi-minute voice calls as minutes and seconds", () => {
    expect(formatLatency(139833)).toBe("2m 20s");
  });
});

describe("formatCost", () => {
  it("returns '-' for null", () => {
    expect(formatCost(null)).toBe("-");
  });

  it("returns '-' for undefined", () => {
    expect(formatCost(undefined)).toBe("-");
  });

  it("returns '-' for NaN", () => {
    expect(formatCost(NaN)).toBe("-");
  });

  it("formats zero as $0.00", () => {
    expect(formatCost(0)).toBe("$0.00");
  });

  it("formats small values with 4 decimals", () => {
    expect(formatCost(0.0015)).toBe("$0.0015");
    expect(formatCost(0.0001)).toBe("$0.0001");
  });

  it("keeps costs below $0.0001 visible instead of rounding to $0.0000", () => {
    // Real OpenRouter generation costs from the R2 run (exact digits preserved).
    expect(formatCost(0.00003054)).toBe("$0.00003054");
    expect(formatCost(0.0000237)).toBe("$0.0000237");
    expect(formatCost(0.000009)).toBe("$0.000009");
    expect(formatCost(0.00009999)).toBe("$0.00009999");
    expect(formatCost(0.0000001)).toBe("$0.0000001");
  });

  it("keeps tiny non-zero costs visible without rounding to $0.00", () => {
    expect(formatCost(0.00000004)).toBe("$0.00000004");
    expect(formatCost(1e-12)).toBe("$0.000000000001");
  });

  it("preserves sub-cent precision for costs in [$0.01, $1) without trailing zeros past cents", () => {
    expect(formatCost(0.052542)).toBe("$0.052542");
    expect(formatCost(0.048064)).toBe("$0.048064");
    expect(formatCost(0.010465)).toBe("$0.010465");
    expect(formatCost(0.05)).toBe("$0.05");
    expect(formatCost(0.1)).toBe("$0.10");
    expect(formatCost(0.25)).toBe("$0.25");
    expect(formatCost(0.6)).toBe("$0.60");
  });

  it("formats larger values with 2 decimals", () => {
    expect(formatCost(0.01)).toBe("$0.01");
    expect(formatCost(1.23)).toBe("$1.23");
    expect(formatCost(100.5)).toBe("$100.50");
  });
});

describe("formatTokenCount", () => {
  it("returns '-' for null", () => {
    expect(formatTokenCount(null)).toBe("-");
  });

  it("returns '-' for undefined", () => {
    expect(formatTokenCount(undefined)).toBe("-");
  });

  it("returns '-' for NaN", () => {
    expect(formatTokenCount(NaN)).toBe("-");
  });

  it("formats zero", () => {
    expect(formatTokenCount(0)).toBe("0");
  });

  it("formats small numbers with locale separator", () => {
    expect(formatTokenCount(999)).toBe("999");
  });

  it("formats thousands with K suffix", () => {
    expect(formatTokenCount(10000)).toBe("10.0K");
    expect(formatTokenCount(12345)).toBe("12.3K");
    expect(formatTokenCount(100000)).toBe("100.0K");
  });
});

describe("getLlmReplyText", () => {
  // Shape as traceAI-anthropic records it.
  const anthropic = (content) => ({
    id: "msg_test",
    content,
    model: "claude-opus-5-5",
    role: "assistant",
    type: "message",
  });

  it("returns Anthropic text blocks and skips thinking", () => {
    const value = anthropic([
      { signature: "<redacted>", thinking: "", type: "thinking" },
      { citations: null, text: "I couldn't create the ticket.", type: "text" },
    ]);
    expect(getLlmReplyText(value)).toBe("I couldn't create the ticket.");
    expect(getLlmReplyText(JSON.stringify(value))).toBe(
      "I couldn't create the ticket.",
    );
  });

  it("returns null for an Anthropic turn with only tool calls", () => {
    const value = anthropic([
      { id: "toolu_1", input: {}, name: "list_teams", type: "tool_use" },
    ]);
    expect(getLlmReplyText(value)).toBeNull();
  });

  it("returns the OpenAI chat completion message, null for tool calls", () => {
    const completion = (message) => ({
      object: "chat.completion",
      choices: [{ index: 0, message: { role: "assistant", ...message } }],
    });
    expect(getLlmReplyText(completion({ content: "Hello there" }))).toBe(
      "Hello there",
    );
    expect(
      getLlmReplyText(completion({ content: null, tool_calls: [{ id: "c" }] })),
    ).toBeNull();
  });

  it("returns OpenAI Responses output text and skips reasoning", () => {
    const value = {
      object: "response",
      output: [
        { type: "reasoning", summary: [] },
        {
          type: "message",
          content: [{ type: "output_text", text: "Hello there" }],
        },
      ],
    };
    expect(getLlmReplyText(value)).toBe("Hello there");
  });

  it("joins Gemini parts and skips thought parts", () => {
    const value = {
      candidates: [
        {
          content: {
            role: "model",
            parts: [
              { text: "planning", thought: true },
              { text: "Hi" },
              { text: " there" },
            ],
          },
        },
      ],
    };
    expect(getLlmReplyText(value)).toBe("Hi there");
  });

  it("returns null for other shapes and cut-off JSON", () => {
    expect(getLlmReplyText({ messages: ['content="hi"'] })).toBeNull();
    expect(getLlmReplyText('{"type":"message","content":[{"ty')).toBeNull();
    expect(getLlmReplyText("plain text")).toBeNull();
  });
});

describe("getLlmPromptText", () => {
  it("returns the last user message with text, skipping tool results", () => {
    const value = {
      model: "claude-test",
      system: "Be brief.",
      messages: [
        { role: "user", content: "First question" },
        { role: "assistant", content: "First answer" },
        { role: "user", content: [{ type: "text", text: "Book a table" }] },
        { role: "assistant", content: [{ type: "tool_use", id: "t1" }] },
        { role: "user", content: [{ type: "tool_result", tool_use_id: "t1" }] },
      ],
    };
    expect(getLlmPromptText(value)).toBe("Book a table");
    expect(getLlmPromptText(JSON.stringify(value.messages))).toBe(
      "Book a table",
    );
  });

  it("reads OpenAI Responses input and Gemini contents", () => {
    expect(getLlmPromptText({ model: "gpt-test", input: "Hi" })).toBe("Hi");
    expect(
      getLlmPromptText({
        contents: [{ role: "user", parts: [{ text: "Hola" }] }],
      }),
    ).toBe("Hola");
  });

  it("returns null for other shapes and plain text", () => {
    expect(getLlmPromptText({ content: "hi" })).toBeNull();
    expect(getLlmPromptText([{ role: "system", content: "x" }])).toBeNull();
    expect(getLlmPromptText("plain text")).toBeNull();
  });
});
