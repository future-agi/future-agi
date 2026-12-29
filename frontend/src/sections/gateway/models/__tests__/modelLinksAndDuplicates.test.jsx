import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { modelPath } from "../modelLinks";
import DuplicateModelNotice from "../duplicateModels";

describe("modelLinks and DuplicateModelNotice", () => {
  it("builds encoded gateway model detail paths", () => {
    expect(modelPath("openai/gpt-4o")).toBe("/dashboard/gateway/models/openai/gpt-4o");
    expect(modelPath("bedrock/anthropic.claude-3:0")).toBe(
      "/dashboard/gateway/models/bedrock/anthropic.claude-3%3A0",
    );
    expect(modelPath("")).toBeNull();
    expect(modelPath(null)).toBeNull();
  });

  it("renders DuplicateModelNotice only when multiple providers serve the same model", () => {
    const { container, rerender } = render(
      <DuplicateModelNotice
        providers={[
          { id: "openai", models: ["gpt-4o"] },
          { id: "anthropic", models: ["claude-sonnet-4-5"] },
        ]}
      />,
    );
    expect(container.firstChild).toBeNull();

    rerender(
      <DuplicateModelNotice
        providers={[
          { id: "openai", models: ["gpt-4o"] },
          { id: "azure", models: ["gpt-4o"] },
        ]}
      />,
    );
    expect(
      screen.getByText("Models listed by more than one provider"),
    ).toBeInTheDocument();
    expect(screen.getByText(/"gpt-4o" is listed by azure and openai/)).toBeInTheDocument();
  });
});
