import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import NavItem from "../nav-item";
import NavList from "../nav-list";

describe("NavItem and NavList title truncation with info badge", () => {
  it("renders NavItem title in an ellipsis-enabled span with full-name tooltip alongside an info mark", () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <NavItem
            title="Default Workspace"
            path="/dashboard/settings/workspace/ws-1"
            depth={1}
            info={<span>Current</span>}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const titleEl = screen.getByText("Default Workspace");
    expect(titleEl).toHaveAttribute("title", "Default Workspace");
    const styles = window.getComputedStyle(titleEl);
    expect(styles.overflow).toBe("hidden");
    expect(styles.textOverflow).toBe("ellipsis");
    expect(styles.whiteSpace).toBe("nowrap");
    expect(screen.getByText("Current")).toBeInTheDocument();
  });

  it("renders NavList title in a block ellipsis-enabled span with full-name tooltip beside Current badge", () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <MemoryRouter>
          <NavList
            depth={1}
            data={{
              title: "Default Workspace",
              path: "/dashboard/settings/workspace/ws-1",
              info: <span>Current</span>,
            }}
          />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const titleEl = screen.getByText("Default Workspace");
    expect(titleEl).toHaveAttribute("title", "Default Workspace");
    const styles = window.getComputedStyle(titleEl);
    expect(styles.display).toBe("block");
    expect(styles.overflow).toBe("hidden");
    expect(styles.textOverflow).toBe("ellipsis");
    expect(styles.whiteSpace).toBe("nowrap");
    expect(screen.getByText("Current")).toBeInTheDocument();
  });
});
