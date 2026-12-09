import { describe, it, expect, vi } from "vitest";
import { render, renderHook, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import MayChangeRow from "../MayChangeRow";
import { useLaunchForm } from "../useLaunchForm";

const SURFACES = [
  { id: "prompt", label: "Instructions", allowed: true, reason: null },
  { id: "tools", label: "Tools", allowed: true, reason: null },
  {
    id: "settings",
    label: "Settings",
    allowed: false,
    reason: "Off in this agent's Constraints.",
  },
  {
    id: "code",
    label: "Code",
    allowed: false,
    reason: "Off in this agent's Constraints.",
  },
];

describe("MayChangeRow", () => {
  it("shows the agent's allowed surfaces, links to Edit agent rules, and narrows within allowed surfaces keeping >=1 on", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    const onEditAgentRules = vi.fn();

    const { rerender } = render(
      <MemoryRouter>
        <MayChangeRow
          surfaces={SURFACES}
          value={["prompt", "tools"]}
          onChange={onChange}
          modelMode="locked"
          agentId="agent-42"
          onEditAgentRules={onEditAgentRules}
        />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("launch-may-change-line")).toHaveTextContent(
      "Instructions, tools · Model locked",
    );
    const editLink = screen.getByTestId("launch-edit-agent-rules");
    expect(editLink).toHaveAttribute(
      "href",
      "/dashboard/agents/connected/agent-42/constraints",
    );

    await user.click(screen.getByTestId("launch-narrow-toggle"));
    expect(
      screen.getByTestId("narrow-surface-chip-prompt"),
    ).toBeInTheDocument();
    expect(screen.getByTestId("narrow-surface-chip-tools")).toBeInTheDocument();
    // Surfaces off in agent Constraints cannot be widened at launch.
    expect(screen.queryByTestId("narrow-surface-chip-settings")).toBeNull();
    expect(screen.queryByTestId("narrow-surface-chip-code")).toBeNull();

    await user.click(screen.getByTestId("narrow-surface-chip-tools"));
    expect(onChange).toHaveBeenCalledWith(["prompt"]);

    // With only 1 surface left on, the remaining chip stays disabled.
    rerender(
      <MemoryRouter>
        <MayChangeRow
          surfaces={SURFACES}
          value={["prompt"]}
          onChange={onChange}
          modelMode="locked"
          agentId="agent-42"
          onEditAgentRules={onEditAgentRules}
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("launch-may-change-line")).toHaveTextContent(
      "narrowed for this epoch",
    );
    expect(screen.getByTestId("narrow-surface-chip-prompt")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("shows can't verify without tracing when model lock cannot be observed", () => {
    render(
      <MemoryRouter>
        <MayChangeRow
          surfaces={SURFACES}
          value={["prompt"]}
          onChange={vi.fn()}
          modelMode="locked"
          modelVerifiable={false}
          agentId="agent-42"
        />
      </MemoryRouter>,
    );
    expect(screen.getByTestId("launch-may-change-line")).toHaveTextContent(
      "Instructions · Model lock: can't verify without tracing",
    );
  });
});

describe("useLaunchForm", () => {
  it("sends agent locked_paths instead of [] and prefills agent max_minutes", () => {
    const defaults = {
      surfaces: [
        {
          id: "prompt" as const,
          label: "Instructions",
          allowed: true,
          reason: null,
        },
        { id: "tools" as const, label: "Tools", allowed: true, reason: null },
      ],
      locked_paths: ["src/billing.py", "prompts/safety.md"],
      budget_credits: 2500,
      budget_credits_max: 50000,
      max_minutes_max: 1440,
      reply_latency_margin_pct: 25,
      cost_margin_pct: 25,
      agent_constraints: {
        surfaces: ["prompt" as const, "tools" as const],
        locked_paths: ["src/billing.py", "prompts/safety.md"],
        model: { mode: "locked" as const, approved: [] },
        budget_credits: 2500,
        max_minutes: 60,
        cost_margin_pct: 25,
        reply_latency_margin_pct: 25,
      },
    };

    const { result } = renderHook(() => useLaunchForm(defaults));
    expect(result.current.body.locked_paths).toEqual([
      "src/billing.py",
      "prompts/safety.md",
    ]);
    expect(result.current.body.max_minutes).toBe(60);
    expect(result.current.body.surfaces).toEqual(["prompt", "tools"]);
  });
});
