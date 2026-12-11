import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";

import EngineText from "../EngineText";

describe("EngineText", () => {
  it("renders plain prose with no code elements", () => {
    const { container } = render(
      <EngineText text="The agent skips lookup before replying." />,
    );
    expect(
      screen.getByText("The agent skips lookup before replying."),
    ).toBeInTheDocument();
    expect(container.querySelectorAll("code")).toHaveLength(0);
  });

  it("renders inline backtick spans as code elements without backticks", () => {
    const { container } = render(
      <EngineText text="Edit `prompts/system.md` under `## Leave`." />,
    );
    const codes = [...container.querySelectorAll("code")].map(
      (el) => el.textContent,
    );
    expect(codes).toEqual(["prompts/system.md", "## Leave"]);
    expect(container.textContent).toBe(
      "Edit prompts/system.md under ## Leave.",
    );
  });

  it("leaves unmatched or multiline backticks as plain text", () => {
    const { container, rerender } = render(
      <EngineText text="Only one `backtick here." />,
    );
    expect(container.querySelectorAll("code")).toHaveLength(0);
    expect(container.textContent).toBe("Only one `backtick here.");

    rerender(<EngineText text={"Line one `start\nend` here."} />);
    expect(container.querySelectorAll("code")).toHaveLength(0);
  });

  it("renders empty string as empty", () => {
    const { container } = render(<EngineText text="" />);
    expect(container).toBeEmptyDOMElement();
  });
});
