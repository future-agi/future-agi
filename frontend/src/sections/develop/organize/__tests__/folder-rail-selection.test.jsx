// The folder rail marks the picked folder with the design system's neutral
// selection tint (action.selected), not MUI's default brand-purple one.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { palette } from "src/theme/palette";
import FolderRail from "../FolderRail";

afterEach(cleanup);

const toRgb = (c) => {
  const el = document.createElement("div");
  el.style.backgroundColor = c;
  return el.style.backgroundColor;
};

describe("FolderRail selection", () => {
  it("the picked row uses the neutral selection tint", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <FolderRail
          folders={[]}
          allCount={3}
          starredCount={0}
          noFolderCount={3}
          pick={{ kind: "all" }}
          onPick={() => {}}
        />
      </QueryClientProvider>,
    );
    const row = screen.getByRole("button", { name: /^All datasets/ });
    expect(row).toHaveClass("Mui-selected");
    expect(getComputedStyle(row).backgroundColor).toBe(
      toRgb(palette("light").action.selected),
    );
  });
});
