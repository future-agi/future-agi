import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import LLMSpan from "../RightSpans/LLMSpan";
import { getLlmData } from "../getSpanData";
import captures from "src/components/traceDetail/__tests__/fixtures/native-anthropic.json";

const nativeJson = (content) =>
  JSON.stringify([{ role: "user", parts: [{ type: "text", content }] }]);

describe.each(captures)(
  "unit: native Anthropic $sdkVersion drawer",
  (capture) => {
    const span = { ...capture, span_attributes: capture.attributes };

    it("extracts native response text without changing the span", () => {
      const before = JSON.stringify(span);
      expect(getLlmData(span, "output").outputMessage).toEqual([
        { role: "assistant", content: ["RESPONSE_SENTINEL"] },
      ]);
      expect(JSON.stringify(span)).toBe(before);
    });

    it("puts system instructions before attribute input messages", () => {
      const source = { span_attributes: capture.attributes };
      expect(getLlmData(source).inputMessage).toEqual([
        { role: "system", content: ["SYSTEM_SENTINEL"] },
        { role: "user", content: ["PROMPT_SENTINEL"] },
      ]);
      // A null column is present, so these attributes are not read.
      expect(getLlmData({ ...source, input: null }).inputMessage).toEqual([]);
    });

    it("renders the message and raw output tabs as text", () => {
      render(
        <LLMSpan
          column={{ headerName: "Output" }}
          tabData={getLlmData(span, "output")}
        />,
      );
      expect(screen.getByText("RESPONSE_SENTINEL")).toBeVisible();
      fireEvent.click(screen.getByRole("tab", { name: "Output" }));
      expect(screen.getByText("RESPONSE_SENTINEL")).toBeVisible();
    });
  },
);

describe("unit: getLlmData native message source", () => {
  const attributes = {
    "gen_ai.input.messages": nativeJson("ATTRIBUTE_PROMPT"),
  };

  it.each([undefined, ""])(
    "falls back to the unindexed attribute for an unset %j column",
    (input) => {
      expect(
        getLlmData({ input, span_attributes: attributes }).inputMessage,
      ).toEqual([{ role: "user", content: ["ATTRIBUTE_PROMPT"] }]);
    },
  );

  it.each([null, "[redacted]"])(
    "treats a present %j column as authoritative",
    (input) => {
      expect(
        getLlmData({ input, span_attributes: attributes }).inputMessage,
      ).toEqual([]);
    },
  );
});

it("unit: legacy drawer keeps same-role messages as separate cards", () => {
  const errors = vi.spyOn(console, "error").mockImplementation(() => {});
  try {
    const output = JSON.stringify(
      ["FIRST_REPLY", "SECOND_REPLY"].map((content) => ({
        role: "assistant",
        parts: [{ type: "text", content }],
      })),
    );
    render(
      <LLMSpan
        column={{ headerName: "Output" }}
        tabData={getLlmData({ output }, "output")}
      />,
    );
    const first = screen.getByText("FIRST_REPLY");
    const second = screen.getByText("SECOND_REPLY");
    expect(first).toBeVisible();
    expect(second).toBeVisible();
    expect(screen.getAllByText("Assistant")).toHaveLength(2);
    expect(
      first.compareDocumentPosition(second) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    const warnings = errors.mock.calls.flat().map(String);
    expect(
      warnings.some((text) => text.includes("two children with the same key")),
    ).toBe(false);
  } finally {
    errors.mockRestore();
  }
});

it.each([
  [
    "tool call",
    {
      type: "tool_call",
      id: "call-1",
      name: "lookup",
      arguments: { query: "*all* rows" },
    },
    '{\n  "query": "*all* rows"\n}\n',
  ],
  [
    "tool response",
    { type: "tool_call_response", id: "call-1", response: "*all* rows" },
    "*all* rows\n",
  ],
])(
  "unit: legacy drawer keeps a %s as JSON in Raw and formats it in Markdown",
  (_label, part, code) => {
    const output = { role: "assistant", content: [part] };
    const { container } = render(
      <LLMSpan
        column={{ headerName: "Output" }}
        tabData={getLlmData({ output }, "output")}
      />,
    );
    expect(screen.getByText('"id"')).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "Markdown" }));
    expect(container.querySelector("pre code").textContent).toBe(code);
    expect(container.querySelector("em")).toBeNull();
    expect(container.querySelector("strong")?.textContent).toBe(part.name);
  },
);

it("unit: legacy drawer tolerates null message entries", () => {
  render(
    <LLMSpan
      column={{ headerName: "Output" }}
      tabData={{
        outputMessage: [null, { role: "assistant", content: "Visible reply" }],
      }}
    />,
  );
  expect(screen.getByText("Visible reply")).toBeVisible();
});
