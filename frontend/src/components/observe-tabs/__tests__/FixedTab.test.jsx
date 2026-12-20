import { describe, it, expect, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import FixedTab from "../FixedTab";
import { registerOfflineIcon } from "src/components/iconify/registry";
import bundled from "src/components/iconify/offline-icons.json";

// The fixture, not FixedTab, owns this prop icon.
registerOfflineIcon("solar:link-linear", bundled["solar:link-linear"]);

describe("FixedTab", () => {
  const defaultProps = {
    tabKey: "traces",
    label: "Trace",
    icon: "solar:link-linear",
    shortcut: "1",
    isActive: false,
    onClick: vi.fn(),
  };

  it("renders the label text", () => {
    const { container } = render(<FixedTab {...defaultProps} />);
    expect(screen.getByText("Trace")).toBeInTheDocument();
    expect(container.querySelector("[data-missing-icon]")).toBeNull();
  });

  it("calls onClick with tabKey when clicked", async () => {
    const onClick = vi.fn();
    render(<FixedTab {...defaultProps} onClick={onClick} />);
    const button = screen.getByRole("button");
    button.click();
    expect(onClick).toHaveBeenCalledWith("traces");
  });

  it("renders with active styling when isActive is true", () => {
    render(<FixedTab {...defaultProps} isActive={true} />);
    const button = screen.getByRole("button");
    // Active tab should have a different visual state (tested via MUI sx)
    expect(button).toBeInTheDocument();
  });

  it("renders without icon when icon prop is not provided", () => {
    render(<FixedTab {...defaultProps} icon={undefined} />);
    expect(screen.getByText("Trace")).toBeInTheDocument();
  });

  it("shows the keyboard shortcut hint ('Press <n>') on hover, not an index like '(n)'", async () => {
    render(<FixedTab {...defaultProps} shortcut="3" />);
    await userEvent.hover(screen.getByRole("button"));
    expect(await screen.findByText("Press 3")).toBeInTheDocument();
  });

  it("keeps Query named without offering an undefined shortcut", async () => {
    render(
      <FixedTab
        {...defaultProps}
        tabKey="query"
        label="Query"
        shortcut={undefined}
      />,
    );
    await userEvent.hover(
      screen.getByRole("button", { name: "Query", exact: true }),
    );
    expect(screen.queryByRole("tooltip")).not.toBeInTheDocument();
  });

  it("does not hint the shortcut on the active tab (pressing it is a no-op)", async () => {
    render(<FixedTab {...defaultProps} shortcut="3" isActive />);
    await userEvent.hover(screen.getByRole("button"));
    expect(screen.queryByText("Press 3")).not.toBeInTheDocument();
  });

  describe("with a tooltip", () => {
    const tipProps = {
      ...defaultProps,
      tabKey: "ask",
      label: "Ask",
      tooltip: "Is this happening?",
    };

    it("shows it on hover, then the shortcut, and keeps the tab's name", async () => {
      render(<FixedTab {...tipProps} shortcut="2" />);
      const tab = screen.getByRole("button", { name: "Ask" });
      await userEvent.hover(tab);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Is this happening? · Press 2",
      );
      expect(tab).toHaveAccessibleName("Ask");
      expect(tab).toHaveAccessibleDescription("Is this happening? · Press 2");
    });

    it("shows it alone with no shortcut", async () => {
      render(<FixedTab {...tipProps} shortcut={undefined} />);
      await userEvent.hover(screen.getByRole("button", { name: "Ask" }));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        /^Is this happening\?$/,
      );
    });

    it("still shows it on the open tab, without the shortcut", async () => {
      render(<FixedTab {...tipProps} shortcut="2" isActive />);
      await userEvent.hover(screen.getByRole("button", { name: "Ask" }));
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        /^Is this happening\?$/,
      );
    });

    it("leads with the lock on a locked tab", async () => {
      render(<FixedTab {...tipProps} shortcut="2" locked />);
      const tab = screen.getByRole("button", {
        name: "Ask, Enterprise feature",
      });
      await userEvent.hover(tab);
      expect(await screen.findByRole("tooltip")).toHaveTextContent(
        "Enterprise feature · Is this happening? · Press 2",
      );
      expect(tab).toHaveAccessibleName("Ask, Enterprise feature");
    });
  });
});
