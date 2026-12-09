import { describe, expect, it, vi } from "vitest";
import { createTheme } from "@mui/material/styles";
import { render, screen } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import TraceTreeV2 from "../TraceTreeV2";

const theme = createTheme({ palette: palette("light") });

const renderTree = (rootStatus) =>
  render(
    <TraceTreeV2
      spans={[
        {
          observation_span: {
            id: "root",
            name: "root-agent",
            observation_type: "chain",
            latency_ms: 2000,
            status: rootStatus,
          },
          children: [
            {
              observation_span: {
                id: "child",
                name: "slow-child",
                observation_type: "llm",
                latency_ms: 1800,
                status: "ERROR",
              },
              children: [],
            },
          ],
        },
      ]}
      onSelectSpan={vi.fn()}
    />,
    { theme },
  );

describe("TraceTreeV2 root latency colour", () => {
  it("keeps an OK root latency neutral even when a child span errors", () => {
    renderTree("OK");
    expect(screen.getByText("2.0s")).toHaveStyle({
      color: theme.palette.text.disabled,
    });
  });

  it("shows the error colour when the root span itself errors", () => {
    renderTree("ERROR");
    expect(screen.getByText("2.0s")).toHaveStyle({
      color: theme.palette.accent.fail,
    });
  });

  it("still flags a slow child span relative to the root", () => {
    renderTree("OK");
    expect(screen.getByText("1.8s")).toHaveStyle({
      color: theme.palette.accent.fail,
    });
  });
});
