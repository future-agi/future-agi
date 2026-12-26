import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import TagRowsDialog from "../TagRowsDialog";

vi.mock("src/sections/common/Tags/useTags", async (importOriginal) => ({
  ...(await importOriginal()),
  useTags: () => ({ data: { tags: [] } }),
}));

const theme = createTheme({ palette: palette("light") });
afterEach(cleanup);

describe("Tag rows dialog", () => {
  it("picks tags from the registry instead of a typed field", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <ThemeProvider theme={theme}>
          <TagRowsDialog open count={2} onClose={() => {}} onApply={() => {}} />
        </ThemeProvider>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("tag-rows-choose")).toBeTruthy();
    expect(screen.queryByTestId("tag-rows-input")).toBeNull();
  });
});
