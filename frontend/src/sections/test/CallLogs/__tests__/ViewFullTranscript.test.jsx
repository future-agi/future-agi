import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { AGENT_TYPES } from "src/sections/agents/constants";
import { getContentMessage } from "../common";
import ViewFullTranscript from "../ViewFullTranscript";

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

vi.mock("src/components/svg-color", () => ({
  default: ({ src }) => <span data-testid={`svg-${src}`} />,
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: ({ text }) => {
    if (typeof text !== "string") {
      throw new TypeError("CellMarkdown expects string text");
    }
    return <span>{text}</span>;
  },
}));

describe("getContentMessage", () => {
  it("extracts string text safely for chat string messages, object messages, and content fallback", () => {
    expect(
      getContentMessage({ messages: ["Hello from chat"] }, AGENT_TYPES.CHAT),
    ).toBe("Hello from chat");

    expect(
      getContentMessage(
        { messages: [{ role: "assistant", content: "Object message text" }] },
        AGENT_TYPES.CHAT,
      ),
    ).toBe("Object message text");

    expect(
      getContentMessage(
        { content: "Fallback chat content" },
        AGENT_TYPES.CHAT,
      ),
    ).toBe("Fallback chat content");
  });

  it("returns empty string for chat tool-only turns and empty array content instead of dumping raw JSON", () => {
    expect(
      getContentMessage(
        {
          messages: [],
          content: [
            {
              role: "assistant",
              tool_calls: [
                { id: "t1", function: { name: "lookup", arguments: "{}" } },
              ],
            },
          ],
        },
        AGENT_TYPES.CHAT,
      ),
    ).toBe("");

    expect(
      getContentMessage({ messages: [], content: [] }, AGENT_TYPES.CHAT),
    ).toBe("");
  });
});

describe("ViewFullTranscript", () => {
  it("renders chat simulation transcripts with object messages, content fallback, snake_case timestamps, and invalid dates without crashing", () => {
    const theme = createTheme();
    const transcript = [
      {
        speaker_role: "user",
        messages: [{ role: "user", content: "Can I return my mug?" }],
        created_at: "2026-12-20T10:00:00Z",
      },
      {
        speaker_role: "assistant",
        content: "Yes, we can process that refund.",
        created_at: "not-a-valid-date",
      },
    ];

    render(
      <ThemeProvider theme={theme}>
        <ViewFullTranscript
          open
          onClose={vi.fn()}
          transcript={transcript}
          agentName="Support Bot"
          simulatorName="Customer"
          callType="Inbound"
          simulationCallType={AGENT_TYPES.CHAT}
        />
      </ThemeProvider>,
    );

    expect(screen.getByText("Call Transcript")).toBeTruthy();
    expect(screen.getByText("Can I return my mug?")).toBeTruthy();
    expect(screen.getByText("Yes, we can process that refund.")).toBeTruthy();
  });
});
