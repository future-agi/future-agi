import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ProviderHealthTable from "./ProviderHealthTable";

describe("ProviderHealthTable", () => {
  it("shows brand names for preset IDs and custom IDs as saved", () => {
    render(
      <ProviderHealthTable
        providerHealth={{
          providers: [
            { name: "openai", display_name: "openai", status: "healthy" },
            { name: "openrouter", display_name: "", status: "healthy" },
            { name: "my-proxy", display_name: "my-proxy", status: "healthy" },
            { name: "anthropic", display_name: "Team key", status: "healthy" },
          ],
        }}
        orgConfig={{
          providers: { openrouter: { models: ["synthetic-model"] } },
        }}
      />,
    );

    expect(screen.getByText("OpenAI")).toBeInTheDocument();
    expect(screen.getByText("OpenRouter")).toBeInTheDocument();
    expect(screen.getByText("my-proxy")).toBeInTheDocument();
    expect(screen.getByText("Team key")).toBeInTheDocument();
    // Models are still looked up by the provider ID.
    expect(screen.getByText("synthetic-model")).toBeInTheDocument();
  });
});
