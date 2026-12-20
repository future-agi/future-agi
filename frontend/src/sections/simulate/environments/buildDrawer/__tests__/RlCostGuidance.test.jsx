import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import FromCodeForm from "../starts/FromCodeForm";
import { RL_ENVIRONMENT_COST_NOTE } from "../starts/fromCode";

describe("RL environment setup cost guidance", () => {
  it("explains sandbox minutes plus model credits in FromCodeForm without promising 0%", () => {
    render(<FromCodeForm />);

    const note = screen.getByTestId("rl-setup-cost-note");
    expect(note).toHaveTextContent(/sandbox minutes/i);
    expect(note).toHaveTextContent(/model credits/i);
    expect(note.textContent).not.toMatch(/0%/);
    expect(RL_ENVIRONMENT_COST_NOTE).not.toMatch(/0%/);
  });
});
