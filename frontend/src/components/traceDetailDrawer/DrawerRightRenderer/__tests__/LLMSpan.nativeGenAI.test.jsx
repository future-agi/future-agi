import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import LLMSpan from "../RightSpans/LLMSpan";
import { getLlmData } from "../getSpanData";
import captures from "src/components/traceDetail/__tests__/fixtures/native-anthropic.json";

const nativeJson = (content) =>
  JSON.stringify([{ role: "user", parts: [{ type: "text", content }] }]);

describe.each(captures)(
  "unit: native Anthropic $variant drawer",
  (capture) => {
    const span = { ...capture, span_attributes: capture.attributes };

    it("extracts native response text without changing the span", () => {
      const before = JSON.stringify(span);
      expect(getLlmData(span, "output").outputMessage).toEqual([
        { role: "assistant", content: ["OSPREY_REPLY"] },
      ]);
      expect(JSON.stringify(span)).toBe(before);
    });

    it("renders the message and raw output tabs as text", () => {
      render(
        <LLMSpan
          column={{ headerName: "Output" }}
          tabData={getLlmData(span, "output")}
        />,
      );
      expect(screen.getByText("OSPREY_REPLY")).toBeVisible();
      const rawOutputTab = screen.getByRole("tab", { name: "Output" });
      fireEvent.click(rawOutputTab);
      expect(screen.getByText("OSPREY_REPLY")).toBeVisible();
    });
  },
);

describe("unit: getLlmData native message source", () => {
  const attributes = {
    "gen_ai.input.messages": nativeJson("ATTRIBUTE_PROMPT"),
  };

  it("falls back to the unindexed attribute when the column is absent", () => {
    expect(getLlmData({ span_attributes: attributes }).inputMessage).toEqual([
      { role: "user", content: ["ATTRIBUTE_PROMPT"] },
    ]);
  });

  it.each([null, "", "[redacted]"])(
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
