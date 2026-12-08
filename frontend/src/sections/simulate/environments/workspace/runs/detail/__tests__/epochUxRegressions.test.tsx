import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { Dialog } from "@mui/material";
import { createTheme } from "@mui/material/styles";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "src/utils/test-utils";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import BuilderConsole from "src/sections/simulate/environments/buildEnvironment/console/BuilderConsole";
import ChatTranscriptPane from "../ChatTranscriptPane";
import { mapCallDetail } from "src/api/simulate-environments/runDetail";
import { isChatRun } from "../trace/traceTable.constants";
import { useActiveLink } from "src/routes/hooks/use-active-link";
import { dismissOpenTooltips } from "src/utils/dismissOpenTooltips";
import { link as linkOverrides } from "src/theme/overrides/components/link";
import { button as buttonOverrides } from "src/theme/overrides/components/button";
import { palette } from "src/theme/palette";

describe("Epoch & workspace UX regressions", () => {
  it("closes a non-beside SideDrawer on Escape when focus falls on document.body, without closing on nested modal Escape", async () => {
    const onDrawerClose = vi.fn();
    const onInnerClose = vi.fn();

    function DrawerWithNestedDialog() {
      const [innerOpen, setInnerOpen] = useState(true);
      return (
        <SideDrawer
          open
          onClose={onDrawerClose}
          title="Fix with your coding agent"
        >
          <div>Brief body</div>
          <Dialog
            open={innerOpen}
            onClose={() => {
              onInnerClose();
              setInnerOpen(false);
            }}
            transitionDuration={0}
          >
            <button type="button">Inner dialog action</button>
          </Dialog>
        </SideDrawer>
      );
    }

    render(<DrawerWithNestedDialog />);
    const innerBtn = screen.getByRole("button", {
      name: "Inner dialog action",
    });
    innerBtn.focus();
    // Pressing Escape inside the synchronous-exit nested Dialog closes ONLY the
    // inner Dialog and must not bubble through to close SideDrawer.
    fireEvent.keyDown(innerBtn, { key: "Escape" });
    expect(onInnerClose).toHaveBeenCalledTimes(1);
    expect(onDrawerClose).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Inner dialog action" }),
      ).toBeNull(),
    );

    // Once focus falls on document.body with no inner overlay, Escape closes SideDrawer.
    (document.activeElement as HTMLElement | null)?.blur?.();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(onDrawerClose).toHaveBeenCalledTimes(1);
  });

  it("dismisses lingering MUI tooltips via anchor mouseleave without dispatching Escape or blurring newly focused drawer elements", () => {
    const onKeyDown = vi.fn();
    document.addEventListener("keydown", onKeyDown);
    const anchor = document.createElement("button");
    anchor.setAttribute("aria-describedby", "stuck-tip-1");
    const tip = document.createElement("div");
    tip.id = "stuck-tip-1";
    tip.setAttribute("role", "tooltip");
    const drawerBtn = document.createElement("button");
    drawerBtn.setAttribute("aria-labelledby", "drawer-title");
    const onLeave = vi.fn();
    anchor.addEventListener("mouseleave", onLeave);
    document.body.append(anchor, tip, drawerBtn);
    try {
      drawerBtn.focus();
      dismissOpenTooltips();
      expect(onLeave).toHaveBeenCalledTimes(1);
      expect(onKeyDown).not.toHaveBeenCalled();
      // Newly focused drawer control must keep focus.
      expect(document.activeElement).toBe(drawerBtn);
    } finally {
      document.removeEventListener("keydown", onKeyDown);
      anchor.remove();
      tip.remove();
      drawerBtn.remove();
    }
  });

  it("renders ChatTranscriptPane with collapsible reasoning and zero signature leak", () => {
    const sig = "EqoBCkYICxgCKkB" + "Z".repeat(1200);
    render(
      <ChatTranscriptPane
        participants={[]}
        turns={[
          {
            role: "agent",
            text: `AIMessage(content=[{'signature': '${sig}', 'thinking': 'Compare return dates.', 'type': 'thinking'}, {'type': 'text', 'text': 'Your item qualifies for return.'}])`,
          },
        ]}
      />,
    );
    expect(
      screen.getByText("Your item qualifies for return."),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain(sig.slice(0, 40));
    expect(screen.queryByText("Compare return dates.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show reasoning" }));
    expect(screen.getByText("Compare return dates.")).toBeInTheDocument();
  });

  it("renders hosted-chat wrapper AIMessage reprs cleanly via mapCallDetail into ChatTranscriptPane", () => {
    const sig = "EqoBCkYICxgCKkB" + "Q".repeat(1600);
    const detail = mapCallDetail({
      id: "call-hosted-1",
      simulation_call_type: "text",
      transcript: [
        {
          id: "t-1",
          speaker_role: "assistant",
          content: [
            {
              role: "assistant",
              content: `[AIMessage(content=[{'type': 'thinking', 'thinking': 'Verify eligibility against policy.', 'signature': '${sig}'}, {'type': 'text', 'text': 'Your booking has been updated.'}], additional_kwargs={}, response_metadata={'model': 'claude-sonnet'})]`,
            },
          ],
        },
      ],
    });
    expect(detail).not.toBeNull();
    render(
      <ChatTranscriptPane participants={[]} turns={detail?.turns || []} />,
    );
    expect(
      screen.getByText("Your booking has been updated."),
    ).toBeInTheDocument();
    expect(document.body.textContent).not.toContain("AIMessage(");
    expect(document.body.textContent).not.toContain("response_metadata");
    expect(document.body.textContent).not.toContain(sig.slice(0, 40));
    expect(screen.queryByText("Verify eligibility against policy.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Show reasoning" }));
    expect(
      screen.getByText("Verify eligibility against policy."),
    ).toBeInTheDocument();
  });

  it("supports predicate paths in useActiveLink so Epoch detail routes highlight Epochs, not Environment", () => {
    const isEpochDetail = (p: string) =>
      /^\/dashboard\/simulate\/environments\/[^/]+\/improvements(?:\/|$)/.test(
        p,
      );
    const envPredicate = (p: string) =>
      p.startsWith("/dashboard/simulate/environments") && !isEpochDetail(p);
    const epochsPredicate = (p: string) =>
      p.startsWith("/dashboard/simulate/improvements") || isEpochDetail(p);

    const wrap = (initialEntry: string) =>
      function RouterWrapper({ children }: { children: React.ReactNode }) {
        return (
          <MemoryRouter initialEntries={[initialEntry]}>
            {children}
          </MemoryRouter>
        );
      };

    const epochDetailPath =
      "/dashboard/simulate/environments/env-1/improvements/fix-42";
    expect(
      renderHook(() => useActiveLink(envPredicate), {
        wrapper: wrap(epochDetailPath),
      }).result.current,
    ).toBe(false);
    expect(
      renderHook(() => useActiveLink(epochsPredicate), {
        wrapper: wrap(epochDetailPath),
      }).result.current,
    ).toBe(true);

    const envWorkspacePath = "/dashboard/simulate/environments/env-1";
    expect(
      renderHook(() => useActiveLink(envPredicate), {
        wrapper: wrap(envWorkspacePath),
      }).result.current,
    ).toBe(true);
    expect(
      renderHook(() => useActiveLink(epochsPredicate), {
        wrapper: wrap(envWorkspacePath),
      }).result.current,
    ).toBe(false);
  });

  it("uses text.link with currentColor decoration for default MuiLink without overriding underline, and gives MuiButton endIcon left margin", () => {
    const darkPalette = palette("dark") as unknown as Record<string, unknown>;
    const darkTheme = createTheme({ palette: darkPalette });
    const linkCfg = linkOverrides(darkTheme);
    expect("defaultProps" in linkCfg.MuiLink).toBe(false);
    const defaultLinkStyles = linkCfg.MuiLink.styleOverrides.root({
      ownerState: { color: "primary" },
    });
    expect(defaultLinkStyles.color).toBe(darkTheme.palette.text.link);
    expect(defaultLinkStyles.textDecorationColor).toBe("currentColor");

    const btnCfg = buttonOverrides(darkTheme);
    const rootOverrides = btnCfg.MuiButton.styleOverrides.root({
      ownerState: { variant: "outlined", color: "primary" },
    });
    const endIconRule = rootOverrides.find(
      (entry: Record<string, unknown>) =>
        entry && "& .MuiButton-endIcon" in entry,
    );
    expect(endIconRule["& .MuiButton-endIcon"]).toMatchObject({
      marginLeft: 6,
      marginRight: 0,
    });
  });

  it("treats both 'text' and 'chat' agent types as chat runs so voice columns stay hidden", () => {
    expect(isChatRun("text", [])).toBe(true);
    expect(isChatRun("chat", [])).toBe(true);
    expect(isChatRun("voice", [])).toBe(false);
    expect(isChatRun(null, [{ simulationCallType: "chat" }])).toBe(true);
  });

  it("hides the intake questions prompt in BuilderConsole when emptyMessage is null", () => {
    const { rerender } = render(
      <BuilderConsole
        turns={[]}
        running={false}
        onSend={vi.fn()}
        emptyMessage={null}
      />,
    );
    expect(
      screen.queryByText("Answer the questions below to kick things off."),
    ).toBeNull();

    rerender(<BuilderConsole turns={[]} running={false} onSend={vi.fn()} />);
    expect(
      screen.getByText("Answer the questions below to kick things off."),
    ).toBeInTheDocument();
  });
});
