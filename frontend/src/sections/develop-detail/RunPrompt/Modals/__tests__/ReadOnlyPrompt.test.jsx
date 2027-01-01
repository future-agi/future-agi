import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ReadOnlyPrompt } from "../ImportPrompt";

describe("ReadOnlyPrompt", () => {
  it("keeps the line breaks of a prompt, with variables in their line", () => {
    render(
      <ReadOnlyPrompt
        title="system"
        prompt={[
          {
            type: "text",
            text: "# Role\nYou review {{language}} code.\n\n# Rules\n- Be brief.",
          },
        ]}
      />,
    );

    const variable = screen.getByText("{{language}}");
    const content = variable.parentElement;
    expect(content.textContent).toBe(
      "# Role\nYou review {{language}} code.\n\n# Rules\n- Be brief.",
    );
    expect(content).toHaveStyle({ whiteSpace: "pre-wrap" });
    // A block element would add line breaks of its own.
    expect(variable.tagName).toBe("SPAN");
  });
});
