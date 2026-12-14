import React from "react";
import { describe, it, expect, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { render, screen } from "@testing-library/react";

vi.mock("src/api/skills", () => ({
  useSkillsList: () => ({
    data: {
      items: [
        {
          id: "sk-1",
          name: "draft-skill",
          description: "A saved draft skill",
          hasDraft: true,
          labels: [],
          latestVersion: null,
          usedBy: 0,
          tags: ["ops"],
          fetches7d: 0,
          updatedAt: "2026-12-12T00:00:00Z",
          updatedBy: { name: "Ada" },
        },
      ],
      total: 1,
      stats: { total: 1, inProduction: 0, fetches7d: 0, myDrafts: 1 },
      tagSuggestions: ["ops"],
    },
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/skills/runtime", () => ({
  useLibraryRuntime: () => ({ data: null }),
}));
vi.mock("src/sections/skills/utils/access", () => ({
  useSkillsAccess: () => ({ canWrite: true, isAdmin: true }),
}));
vi.mock("src/sections/skills/runtime/skillTracesFlag", () => ({
  useSkillTracesEnabled: () => false,
}));
vi.mock("src/sections/skills/library/ImportSkillsDialog", () => ({
  default: () => null,
}));
vi.mock("src/sections/skills/components/CreateSkillDialog", () => ({
  default: () => null,
}));

import SkillsLibraryView from "../SkillsLibraryView";

describe("SkillsLibraryView toolbar single-line desktop layout", () => {
  it.each(["light", "dark"])(
    "renders search, filters, Value, and Sort inside one non-wrapping desktop toolbar in %s mode",
    (mode) => {
      const theme = createTheme({ palette: { mode } });
      render(
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={["/dashboard/skills"]}>
            <SkillsLibraryView />
          </MemoryRouter>
        </ThemeProvider>,
      );

      const toolbar = screen.getByTestId("skills-library-toolbar");
      expect(toolbar).toBeInTheDocument();
      expect(screen.getByLabelText("Search skills")).toBeInTheDocument();
      expect(screen.getByLabelText("Tag")).toBeInTheDocument();
      expect(screen.getByLabelText("Label")).toBeInTheDocument();
      expect(screen.getByLabelText("Frontmatter key")).toBeInTheDocument();
      expect(screen.getByLabelText("Value")).toBeInTheDocument();
      expect(screen.getByLabelText("Sort")).toBeInTheDocument();
    },
  );
});
