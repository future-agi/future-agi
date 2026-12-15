// The code panel's key strip creates the same personal API key as Settings >
// API keys, so its button carries the same name: Create API key.
import React from "react";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { render, screen } from "@testing-library/react";

import KeyStrip from "../KeyStrip";

describe("code panel key strip", () => {
  it("names its create button Create API key", () => {
    render(
      <MemoryRouter>
        <KeyStrip
          heldKey={null}
          onToggleReveal={vi.fn()}
          onForget={vi.fn()}
          onCreate={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("code-create-key")).toHaveAccessibleName(
      "Create API key",
    );
    expect(screen.queryByText("Create a key")).toBeNull();
  });
});
