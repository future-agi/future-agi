import React from "react";
import { expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import DrawerRightRenderer from "../DrawerRightRenderer";

const llmSpanProps = vi.hoisted(() => vi.fn());

vi.mock("../RightSpans/LLMSpan", () => ({
  default: (props) => {
    llmSpanProps(props);
    return null;
  },
}));
vi.mock("../../dialogue-boxes/add-to-dataset", () => ({
  default: () => null,
}));
vi.mock("../../dialogue-boxes/create-new-dataset", () => ({
  default: () => null,
}));

it("unit: reads the messages of a span once across re-renders", () => {
  const span = {
    observation_type: "llm",
    input: "Prompt",
    output: "Reply",
    span_attributes: { "llm.invocationParameters": { temperature: 0 } },
  };
  const { rerender } = render(<DrawerRightRenderer observationSpan={span} />);
  rerender(<DrawerRightRenderer observationSpan={span} />);
  // Each render passes the input, then the output, to its own card.
  const [input, output, nextInput, nextOutput] = llmSpanProps.mock.calls.map(
    ([props]) => props.tabData,
  );
  expect(input).toEqual({
    inputMessage: [],
    input: "Prompt",
    invocationParams: { temperature: 0 },
  });
  expect(nextInput).toBe(input);
  expect(nextOutput).toBe(output);

  rerender(
    <DrawerRightRenderer observationSpan={{ ...span, output: "Next reply" }} />,
  );
  expect(llmSpanProps.mock.lastCall[0].tabData.output).toBe("Next reply");
});
