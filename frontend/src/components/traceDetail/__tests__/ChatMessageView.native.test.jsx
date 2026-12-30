import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ChatMessageView from "../ChatMessageView";

const native = (role, content) => ({
  role,
  parts: [{ type: "text", content }],
});

describe("unit: ChatMessageView native GenAI tool parts", () => {
  const renderPart = (part) =>
    render(<ChatMessageView output={[{ role: "assistant", parts: [part] }]} />)
      .container;
  const codeBlocks = (container) =>
    [...container.querySelectorAll("pre code")].map((node) => node.textContent);
  const call = { type: "tool_call", id: "call-1", name: "lookup" };
  const reply = { type: "tool_call_response", id: "call-1" };
  const fenced = "Rows:\n```\n*raw*\n```";

  it.each([
    ["indents arguments", { ...call, arguments: { a: 1 } }, '{\n  "a": 1\n}'],
    ["indents JSON text", { ...call, arguments: '{"a":1}' }, '{\n  "a": 1\n}'],
    [
      "keeps long numbers as sent",
      { ...call, arguments: '{"a":1735470000.123456789}' },
      '{"a":1735470000.123456789}',
    ],
    [
      "shows a call without arguments whole",
      call,
      JSON.stringify(call, null, 2),
    ],
    ["shows response text as sent", { ...reply, response: "*ok*" }, "*ok*"],
    ["fits its fence to the text", { ...reply, response: fenced }, fenced],
    [
      "shows a response in another field whole",
      { ...reply, result: "ok" },
      JSON.stringify({ ...reply, result: "ok" }, null, 2),
    ],
  ])("%s in one code block", (_label, part, code) => {
    const container = renderPart(part);
    expect(codeBlocks(container)).toEqual([`${code}\n`]);
    expect(container.querySelector("em")).toBeNull();
    expect(container.querySelector("strong")?.textContent).toBe(part.name);
  });

  it("shows the characters of a tool name as they are", () => {
    const name = "*find*_rows_[0]`x`";
    const container = renderPart({ ...call, name, arguments: {} });
    expect(container.querySelector("strong").textContent).toBe(name);
    expect(container.querySelector("em")).toBeNull();
  });

  it("wraps a long value inside the card", () => {
    const container = renderPart({ ...reply, response: "x".repeat(500) });
    expect(container.querySelector("pre")).toHaveStyle({
      whiteSpace: "pre-wrap",
      overflowWrap: "anywhere",
    });
  });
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
