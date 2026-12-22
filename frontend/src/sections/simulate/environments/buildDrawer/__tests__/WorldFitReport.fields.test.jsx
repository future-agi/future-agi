import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import WorldFitReport from "../starts/WorldFitReport";

const fit = {
  agent_tools: [{ name: "post_reply" }],
  rows: [
    {
      world: "slack_send_message",
      agent: "post_reply",
      kind: "mapped",
      missing_fields: ["approval_id"],
    },
    {
      world: "lookup_ticket",
      agent: null,
      kind: "unmapped",
    },
  ],
  requires_mapping_review: true,
  total: 2,
  unmeasured: [{ key: "approved-reply", title: "Approved reply" }],
  platform_actions: [],
};

describe("required tool fields", () => {
  it("shows the field blocker before opening the mapped tools", () => {
    render(<WorldFitReport agentName="Support" fit={fit} onPair={vi.fn()} />);
    expect(
      screen.getByText(/post_reply is missing fields.*approval_id/),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Mapped tools 1" }),
    ).toHaveAttribute("aria-expanded", "false");
  });

  it("does not show stale field blockers while recounting a changed pairing", () => {
    render(
      <WorldFitReport
        agentName="Support"
        fit={fit}
        counting
        onPair={vi.fn()}
      />,
    );
    expect(
      screen.queryByText(/post_reply is missing fields/),
    ).not.toBeInTheDocument();
  });


  it("renders conversation-only ready verdict for HTTP chat endpoints without tool selects", () => {
    render(
      <WorldFitReport
        agentName="HTTP Bot"
        fit={{
          agent_tools: [],
          rows: [{ world: "lookup_ticket", agent: null, kind: "unmapped" }],
          requires_mapping_review: false,
          total: 3,
          unmeasured: [],
          platform_actions: [],
        }}
        conversationOnly
        onPair={vi.fn()}
      />,
    );
    expect(
      screen.getByText(/all 3 cases can be measured over HTTP chat with HTTP Bot/),
    ).toBeVisible();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.getByText("lookup_ticket")).toBeVisible();
  });
});
