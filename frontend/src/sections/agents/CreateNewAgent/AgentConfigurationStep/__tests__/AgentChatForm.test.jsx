import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { useForm } from "react-hook-form";
import AgentChatForm from "../AgentChatForm";

vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: ({ fieldName }) => (
      <div data-testid="model-dropdown">{fieldName}</div>
    ),
  }),
);

vi.mock("src/components/custom-model-dropdown/PickedModelNotice", () => ({
  default: ({ modelName }) => (
    <div data-testid="picked-model-notice">{modelName}</div>
  ),
}));

// eslint-disable-next-line react/prop-types
function Harness({ defaultModel }) {
  const { control } = useForm({ defaultValues: { model: defaultModel } });
  return <AgentChatForm control={control} />;
}

describe("AgentChatForm", () => {
  it("passes the watched model value to PickedModelNotice", () => {
    render(<Harness defaultModel="gpt-4o-mini" />);
    expect(screen.getByTestId("model-dropdown")).toHaveTextContent("model");
    expect(screen.getByTestId("picked-model-notice")).toHaveTextContent(
      "gpt-4o-mini",
    );
  });
});
