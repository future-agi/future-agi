import React from "react";
import { describe, expect, it } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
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

  it("links each row by its provider ID when two share a label", async () => {
    render(
      <ProviderHealthTable
        providerHealth={{
          providers: [
            { name: "openai", display_name: "openai", status: "healthy" },
            { name: "my-proxy", display_name: "OpenAI", status: "healthy" },
          ],
        }}
      />,
    );

    const rows = screen.getAllByText("OpenAI");
    expect(rows).toHaveLength(2);
    await userEvent.click(rows[0]);
    expect(window.location.search).toBe("?provider=openai");
    await userEvent.click(rows[1]);
    expect(window.location.search).toBe("?provider=my-proxy");
  });
});
