import React from "react";
import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ConversationCard, {
  CONVERSATION_CARD_CONTENT_SX,
} from "../ConversationCard";

describe("ConversationCard layout", () => {
  it("caps conversation content to the parent container", () => {
    expect(CONVERSATION_CARD_CONTENT_SX).toMatchObject({
      width: "100%",
      maxWidth: "40vw",
      minWidth: 0,
      overflow: "hidden",
    });
  });
});

const card = (cellValue) => (
  <ConversationCard value={{ cellValue }} column={{ dataType: "text" }} />
);

describe("ConversationCard markdown view shows the stored text", () => {
  it("keeps a fenced code reply as a code block with its indentation", () => {
    const { container } = render(
      card(
        "```python\ndef add(a, b):\n    # sum two numbers\n    return a + b\n```",
      ),
    );

    const code = container.querySelector("pre code");
    expect(code).not.toBeNull();
    expect(code.textContent).toContain("    return a + b");
    expect(container.querySelector("h1")).toBeNull();
  });

  it("does not turn ' - ' in a question into a list item", () => {
    const { container } = render(card("Is 10 - 3 = 7?"));

    expect(container.querySelector("li")).toBeNull();
    expect(screen.getByText("Is 10 - 3 = 7?")).toBeInTheDocument();
  });

  it("keeps line breaks and lists when a long turn is collapsed", () => {
    const filler = Array.from({ length: 150 }, (_, i) => `word${i}`).join(" ");
    const { container } = render(
      card(`Steps:\n\n- one\n- two\n- three\n\n${filler}`),
    );

    expect(container.querySelectorAll("li")).toHaveLength(3);
    // 7 words before the filler ("Steps:", three "-" and three items).
    expect(container.textContent).toContain("word92...");
    expect(container.textContent).not.toContain("word93");

    fireEvent.click(screen.getByRole("button", { name: "See more" }));
    expect(container.textContent).toContain("word149");
    expect(container.querySelectorAll("li")).toHaveLength(3);
  });
});
