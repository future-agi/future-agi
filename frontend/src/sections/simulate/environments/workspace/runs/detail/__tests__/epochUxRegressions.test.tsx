import { describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { createTheme } from "@mui/material/styles";
import { fireEvent, render, renderHook, screen } from "src/utils/test-utils";
import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";
import BuilderConsole from "src/sections/simulate/environments/buildEnvironment/console/BuilderConsole";
import ChatTranscriptPane from "../ChatTranscriptPane";
import { isChatRun } from "../trace/traceTable.constants";
import { useActiveLink } from "src/routes/hooks/use-active-link";
import { dismissOpenTooltips } from "src/utils/dismissOpenTooltips";
import { link as linkOverrides } from "src/theme/overrides/components/link";
import { button as buttonOverrides } from "src/theme/overrides/components/button";
import { palette } from "src/theme/palette";

describe("Epoch & workspace UX regressions (TH-13998, TH-14013, TH-14017)", () => {
  it("closes a non-beside SideDrawer on Escape even when focus falls on document.body (TH-13998)", () => {
    const onClose = vi.fn();
    render(
      <SideDrawer open onClose={onClose} title="Fix with your coding agent">
        <div>Brief body</div>
      </SideDrawer>,
    );
    (document.activeElement as HTMLElement | null)?.blur?.();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("dismisses lingering MUI tooltips via anchor mouseleave without dispatching Escape (TH-13998)", () => {
    const onKeyDown = vi.fn();
    document.addEventListener("keydown", onKeyDown);
    const anchor = document.createElement("button");
    anchor.setAttribute("aria-describedby", "stuck-tip-1");
    const tip = document.createElement("div");
    tip.id = "stuck-tip-1";
    tip.setAttribute("role", "tooltip");
    const onLeave = vi.fn();
    anchor.addEventListener("mouseleave", onLeave);
    document.body.append(anchor, tip);
    try {
      dismissOpenTooltips();
      expect(onLeave).toHaveBeenCalledTimes(1);
      expect(onKeyDown).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener("keydown", onKeyDown);
      anchor.remove();
      tip.remove();
    }
  });

  it("renders ChatTranscriptPane with collapsible reasoning and zero signature leak (TH-13998)", () => {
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

  it("supports predicate paths in useActiveLink so Epoch detail routes highlight Epochs, not Environment (TH-14013)", () => {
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

  it("uses text.link for default MuiLink in dark mode and gives MuiButton endIcon left margin (TH-14017)", () => {
    const darkPalette = palette("dark") as unknown as Record<string, unknown>;
    const darkTheme = createTheme({ palette: darkPalette });
    const linkCfg = linkOverrides(darkTheme);
    const defaultLinkStyles = linkCfg.MuiLink.styleOverrides.root({
      ownerState: { color: "primary" },
    });
    expect(defaultLinkStyles.color).toBe(darkTheme.palette.text.link);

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

  it("treats both 'text' and 'chat' agent types as chat runs so voice columns stay hidden (TH-14017)", () => {
    expect(isChatRun("text", [])).toBe(true);
    expect(isChatRun("chat", [])).toBe(true);
    expect(isChatRun("voice", [])).toBe(false);
    expect(isChatRun(null, [{ simulationCallType: "chat" }])).toBe(true);
  });

  it("hides the intake questions prompt in BuilderConsole when emptyMessage is null (TH-14017)", () => {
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
