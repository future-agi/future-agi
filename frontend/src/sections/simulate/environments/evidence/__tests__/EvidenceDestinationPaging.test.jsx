import { expect, it, vi } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import CreateEnvironmentTestDialog from "../CreateEnvironmentTestDialog";

const fixtures = vi.hoisted(() => ({
  environments: Array.from({ length: 101 }, (_, i) => ({
    id: `env-${i}`,
    name: i === 100 ? "Older destination" : `Recent ${i}`,
  })),
  mutate: vi.fn(),
}));
vi.mock("src/api/simulate-environments/environments", () => ({
  useMyEnvironments: ({ page, pageSize, filters }) => {
    const term = filters?.search?.toLowerCase() ?? "";
    const matches = fixtures.environments.filter((e) =>
      e.name.toLowerCase().includes(term),
    );
    return {
      data: {
        rows: matches.slice(page * pageSize, (page + 1) * pageSize),
        total: matches.length,
      },
    };
  },
}));
vi.mock(
  "src/api/simulate-environments/evidenceImports",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useCreateEvidenceImport: () => ({ mutate: fixtures.mutate }),
  }),
);

it("pages and searches server destinations without replacing the selected sessions", async () => {
  render(
    <CreateEnvironmentTestDialog
      open
      projectId="p1"
      sourceKind="session"
      ids={["s1", "s2"]}
    />,
  );
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /next page/i }));
  await user.click(screen.getByRole("combobox"));
  expect(
    screen.queryByRole("option", { name: "Recent 0" }),
  ).not.toBeInTheDocument();
  await user.keyboard("{Escape}");
  await user.type(
    screen.getByRole("textbox", { name: /search environments/i }),
    "Older destination",
  );
  await user.click(await screen.findByRole("combobox"));
  await user.click(screen.getByRole("option", { name: /Older destination/ }));
  await user.click(
    screen.getByRole("button", { name: "Create environment test" }),
  );
  expect(fixtures.mutate).toHaveBeenCalledWith(
    {
      envId: "env-100",
      projectId: "p1",
      sourceKind: "session",
      ids: ["s1", "s2"],
    },
    expect.anything(),
  );
});
