// At desktop width the picker opens from the left edge of its tile, so it
// stays inside the drawer instead of reaching over the page behind it.
import React from "react";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

const seen = vi.hoisted(() => ({ props: null }));
vi.mock("@mui/material", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    // eslint-disable-next-line react/prop-types
    Popover: (props) => {
      seen.props = props;
      return null;
    },
  };
});
vi.mock("src/api/develop/prompt", () => ({
  usePromptExecutions: () => ({
    isPending: false,
    isError: false,
    data: { pages: [{ results: [] }] },
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/experiment/use-get-agents", () => ({
  useGetListOfAgents: () => ({
    isPending: true,
    isError: false,
    data: undefined,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import RunTargetPicker from "../RunTargetPicker";

afterEach(cleanup);

describe("run target picker placement on a wide screen", () => {
  it("grows to the right from the tile's left edge", () => {
    window.matchMedia = () => ({
      matches: false,
      media: "",
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
    });
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    render(
      <RunTargetPicker
        anchorEl={anchor}
        type="prompt"
        onPick={vi.fn()}
        onClose={vi.fn()}
      />,
    );
    expect(seen.props.anchorOrigin.horizontal).toBe("left");
    expect(seen.props.transformOrigin.horizontal).toBe("left");
  });

  it("dims the page behind it, so the tiles under it are not read as live", () => {
    const backdrop = seen.props.slotProps.root.slotProps.backdrop;
    expect(backdrop.invisible).toBe(false);
    expect(backdrop.sx.bgcolor).toBeTruthy();
  });
});
