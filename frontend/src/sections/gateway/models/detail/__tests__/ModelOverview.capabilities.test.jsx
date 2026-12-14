import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

import ModelOverview, { capabilityBadges } from "../ModelOverview";

vi.mock("../ModelHealth", () => ({ default: () => null }));

describe("ModelOverview truthful capabilities", () => {
  it("reports zero fake capabilities for an embeddings model with no reported capabilities", () => {
    const row = {
      id: "openai/text-embedding-3-large",
      name: "Text Embedding 3 Large",
      vendorName: "OpenAI",
      type: "embedding",
      capabilities: [],
      ownRoutes: [],
      accessReason: "",
      model: {
        id: "openai/text-embedding-3-large",
        provider: "openai",
        supported_parameters: [],
      },
    };

    expect(capabilityBadges(row)).toEqual([]);

    render(
      <MemoryRouter>
        <ModelOverview row={row} baseUrl="https://gateway.example.test/v1" />
      </MemoryRouter>,
    );

    expect(screen.queryByTestId("model-hero-capabilities")).toBeNull();
    expect(screen.queryByText("Streaming")).toBeNull();
    expect(screen.queryByText("Tool Calling")).toBeNull();
    expect(screen.queryByText("JSON Mode")).toBeNull();
    expect(screen.queryByText("Reasoning")).toBeNull();
    expect(
      screen.getByText("This model reports no extra capabilities."),
    ).toBeTruthy();
  });

  it("does not infer Reasoning from model ID substrings on image/audio models", () => {
    const row = {
      id: "vendor/opus-audio-r1-o3",
      name: "Opus Audio R1",
      vendorName: "Vendor",
      type: "audio",
      capabilities: [],
      model: {
        id: "vendor/opus-audio-r1-o3",
        supported_parameters: [],
      },
    };

    expect(capabilityBadges(row)).toEqual([]);
  });

  it("renders only real catalog capabilities for chat models", () => {
    const row = {
      id: "openai/gpt-4o",
      name: "GPT-4o",
      vendorName: "OpenAI",
      type: "chat",
      capabilities: ["vision", "tools"],
      model: {
        id: "openai/gpt-4o",
        input_modalities: ["text", "image"],
        supported_parameters: ["tools"],
      },
    };

    const labels = capabilityBadges(row).map((b) => b.label);
    expect(labels.some((l) => /image|vision/i.test(l))).toBe(true);
    expect(labels.some((l) => /tool/i.test(l))).toBe(true);
    expect(labels).not.toContain("Streaming");
    expect(labels).not.toContain("Reasoning");
    expect(labels).not.toContain("JSON Mode");
  });
});
