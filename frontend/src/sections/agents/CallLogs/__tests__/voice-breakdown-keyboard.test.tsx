import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import AnnotationHeaderCellRenderer from "../AnnotationHeaderCellRenderer";
import VoiceLatencyCell from "../VoiceLatencyCell";
import VoiceTokenCell from "../VoiceTokenCell";

const CALL = {
  avg_agent_latency_ms: 900,
  modelLatencyAverage: 400,
  prompt_tokens: 119318,
  completion_tokens: 846,
};

describe("a call's breakdowns", () => {
  it.each([
    ["latency", VoiceLatencyCell, "Show latency breakdown", "LLM400"],
    ["tokens", VoiceTokenCell, "Show token breakdown", "Input tokens119,318"],
  ])(
    "shows the %s breakdown on focus, and doesn't open the call when pressed",
    async (_what, Cell, name, line) => {
      const openCall = vi.fn();
      render(
        <div role="presentation" onClick={openCall}>
          <Cell data={CALL} />
        </div>,
      );

      const button = screen.getByRole("button", { name });
      await userEvent.tab();
      expect(button).toHaveFocus();
      expect(await screen.findByRole("tooltip")).toHaveTextContent(line);

      await userEvent.keyboard("{Enter}");
      expect(openCall).not.toHaveBeenCalled();
    },
  );
});

describe("an annotation column's header", () => {
  it("names the column its options button belongs to", async () => {
    render(
      <AnnotationHeaderCellRenderer displayName="Tone" metricId="label-1" />,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "Options for Tone" }),
    );

    expect(
      await screen.findByRole("menuitem", { name: "View all responses" }),
    ).toBeInTheDocument();
  });
});
