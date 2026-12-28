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

  it("hides Σ total when prompt/completion are present without a positive total", () => {
    for (const totalTokens of [null, 0]) {
      const { container, unmount } = render(
        <ChatMessageView
          input={JSON.stringify([native("user", "HI")])}
          output={JSON.stringify([native("assistant", "HELLO")])}
          promptTokens={120}
          completionTokens={45}
          totalTokens={totalTokens}
        />,
      );
      expect(container.textContent).toContain("120");
      expect(container.textContent).toContain("45");
      expect(container.textContent).not.toContain("Σ");
      unmount();
    }
  });

  it("renders (Σ total) when totalTokens is positive", () => {
    const { container } = render(
      <ChatMessageView
        input={JSON.stringify([native("user", "HI")])}
        output={JSON.stringify([native("assistant", "HELLO")])}
        promptTokens={120}
        completionTokens={45}
        totalTokens={165}
      />,
    );
    expect(container.textContent).toContain("(Σ 165)");
  });

  it("does not render 0 tokens or bare 0 for completion-only spans without total", () => {
    for (const props of [
      { completionTokens: 45 },
      { promptTokens: 0, completionTokens: 45, totalTokens: 0 },
    ]) {
      const { container, unmount } = render(
        <ChatMessageView
          input={JSON.stringify([native("user", "HI")])}
          output={JSON.stringify([native("assistant", "HELLO")])}
          {...props}
        />,
      );
      expect(container.textContent).not.toContain("tokens");
      const textNodes = Array.from(container.querySelectorAll("*"))
        .map((el) => el.textContent?.trim())
        .filter((t) => t === "0");
      expect(textNodes).toEqual([]);
      unmount();
    }
  });
});
