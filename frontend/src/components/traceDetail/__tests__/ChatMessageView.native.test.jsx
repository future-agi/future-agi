import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ChatMessageView from "../ChatMessageView";

const native = (role, content) => ({
  role,
  parts: [{ type: "text", content }],
});

describe("unit: ChatMessageView native GenAI text parts", () => {
  it("renders native input and output text parts as text, in order", () => {
    const { container } = render(
      <ChatMessageView
        input={JSON.stringify([
          native("system", "SYSTEM"),
          native("user", "PROMPT"),
        ])}
        output={JSON.stringify([
          native("assistant", "FIRST"),
          native("assistant", "SECOND"),
        ])}
      />,
    );
    const texts = screen.getAllByText(/^(SYSTEM|PROMPT|FIRST|SECOND)$/, {
      selector: "p",
    });
    texts.forEach((node) => expect(node).toBeVisible());
    expect(texts.map((node) => node.textContent)).toEqual([
      "SYSTEM",
      "PROMPT",
      "FIRST",
      "SECOND",
    ]);
    expect(container.textContent).not.toContain('"type":"text"');
  });

  it("normalizes native attribute input and output messages", () => {
    const { container } = render(
      <ChatMessageView
        attrInputMessages={[native("user", "ATTR_PROMPT")]}
        attrOutputMessages={[native("assistant", "ATTR_REPLY")]}
      />,
    );
    expect(screen.getByText("ATTR_PROMPT", { selector: "p" })).toBeVisible();
    expect(screen.getByText("ATTR_REPLY", { selector: "p" })).toBeVisible();
    expect(container.textContent).not.toContain('"type":"text"');
  });
});
