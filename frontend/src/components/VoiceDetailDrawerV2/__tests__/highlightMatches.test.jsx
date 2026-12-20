import { describe, it, expect } from "vitest";
import { render } from "@testing-library/react";
import { highlightMatches } from "../highlightMatches";

describe("highlightMatches", () => {
  it("marks the right letters after a character that lowercases longer", () => {
    // "İ".toLowerCase() is two code units; marks must not slide past it.
    const { container } = render(
      <p>{highlightMatches("İstanbul STAN", "stan")}</p>,
    );
    expect(
      [...container.querySelectorAll("mark")].map((m) => m.textContent),
    ).toEqual(["stan", "STAN"]);
  });
});
