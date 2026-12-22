import React, { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() =>
      Promise.resolve({
        data: { result: { base_columns: ["question", "answer"] } },
      }),
    ),
  },
  endpoints: { dataset: { baseColumndata: "/base-columns/" } },
}));

const { default: CompareDatasetDrawer } = await import(
  "../CompareDatasetDrawer"
);
const { default: BaseColumnDrawer } = await import("../BaseColumnsDrawer");

const options = [
  { value: "a", label: "Current dataset" },
  { value: "b", label: "Product feedback" },
];

// The dataset page and the compare page: the Compare datasets drawer stays
// open while Select Base Columns is opened from its Open button.
function ComparePage() {
  const [compareOpen, setCompareOpen] = useState(false);
  const [baseOpen, setBaseOpen] = useState(false);
  const [sel, setSel] = useState({ ids: [], values: [] });
  const [baseColumn, setBaseColumn] = useState(null);
  return (
    <>
      <button type="button" onClick={() => setCompareOpen(true)}>
        Compare datasets
      </button>
      {compareOpen ? (
        <CompareDatasetDrawer
          compareDatasetDrawerVisible={compareOpen}
          onCompareDatasetDrawerClose={() => setCompareOpen(false)}
          setCompareDatasetDrawerVisible={setCompareOpen}
          datasetOptions={options}
          setBaseColumnDrawerVisible={setBaseOpen}
          onSelectedDatasetsChange={(ids, values) => setSel({ ids, values })}
        />
      ) : null}
      {sel.ids.length ? (
        <BaseColumnDrawer
          setIsCompareDataset={vi.fn()}
          baseColumnDrawerVisible={baseOpen}
          selectedDatasets={sel.ids}
          onBaseColumnDrawerClose={() => setBaseOpen(false)}
          onCompareDatasetDrawerClose={() => setCompareOpen(false)}
          selectedValue={baseColumn}
          setSelectedValue={setBaseColumn}
          setCurrentTab={vi.fn()}
          setIsCommonColumn={vi.fn()}
          selectedDatasetsValues={sel.values}
        />
      ) : null}
    </>
  );
}

// The datasets list: Select Base Columns opened straight from a button.
function ListPage() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Compare selected
      </button>
      <BaseColumnDrawer
        baseColumnDrawerVisible={open}
        selectedDatasets={["a", "b"]}
        onBaseColumnDrawerClose={() => setOpen(false)}
        selectedDatasetsValues={["Current dataset", "Product feedback"]}
        compareFromOutside
      />
    </>
  );
}

function renderPage(page) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={["/datasets/a"]}>
          <Routes>
            <Route path="/datasets/:dataset" element={page} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

async function openBaseColumns(user) {
  const pageButton = screen.getByRole("button", { name: "Compare datasets" });
  await user.click(pageButton);
  const compare = screen.getByRole("dialog", { name: "Compare datasets" });
  await user.click(
    within(compare).getByRole("checkbox", { name: "Product feedback" }),
  );
  const openButton = within(compare).getByRole("button", { name: "Open" });
  await user.click(openButton);
  return { pageButton, openButton };
}

// The drawer paper, found by its text so the lookup works even when the
// drawer is hidden from assistive technology.
const basePaper = () =>
  screen.getByText("Select Base Columns").closest(".MuiDrawer-paper");

async function tabUntil(user, paper, target, max = 12) {
  for (let i = 0; i < max && document.activeElement !== target; i += 1) {
    await user.tab();
    expect(paper.contains(document.activeElement)).toBe(true);
  }
  expect(document.activeElement).toBe(target);
}

describe("Select Base Columns from the Compare datasets drawer", () => {
  it("is a named dialog whose columns and Compare are reachable with Tab", async () => {
    const user = userEvent.setup();
    renderPage(<ComparePage />);
    await openBaseColumns(user);

    const paper = basePaper();
    const radios = await within(paper).findAllByRole("radio");
    expect(radios).toHaveLength(2);
    const dialog = screen.getByRole("dialog", { name: "Select Base Columns" });
    expect(dialog).toBe(paper);
    await waitFor(() =>
      expect(paper.contains(document.activeElement)).toBe(true),
    );

    await tabUntil(user, paper, radios[0]);
    await user.keyboard(" ");
    expect(radios[0]).toBeChecked();

    const compareButton = within(dialog).getByRole("button", {
      name: "Compare",
    });
    expect(compareButton).toBeEnabled();
    await tabUntil(user, paper, compareButton);

    // Focus stays in the dialog: Tab from its last control wraps to Close.
    const close = within(dialog).getByRole("button", { name: "Close" });
    await tabUntil(user, paper, close);
  });

  it("closes only the active drawer on Escape and restores its Open button", async () => {
    const user = userEvent.setup();
    renderPage(<ComparePage />);
    const { pageButton, openButton } = await openBaseColumns(user);
    await within(basePaper()).findAllByRole("radio");

    const leaveBaseColumns = async () => {
      await user.keyboard("{Escape}");
      await waitFor(() => {
        expect(
          screen.queryByRole("dialog", { name: "Select Base Columns" }),
        ).not.toBeInTheDocument();
        const previousDrawer = screen.getByRole("dialog", {
          name: "Compare datasets",
        });
        expect(previousDrawer).toContainElement(openButton);
        expect(openButton).toHaveFocus();
      });
    };

    await leaveBaseColumns();
    await user.keyboard("{Enter}");
    const reopened = await screen.findByRole("dialog", {
      name: "Select Base Columns",
    });
    await within(reopened).findAllByRole("radio");
    expect(reopened).toContainElement(document.activeElement);
    await leaveBaseColumns();

    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(pageButton).toHaveFocus();
  });

  it("goes Back to Compare datasets with focus on its Open button", async () => {
    const user = userEvent.setup();
    renderPage(<ComparePage />);
    await openBaseColumns(user);
    const dialog = await screen.findByRole("dialog", {
      name: "Select Base Columns",
    });
    await within(dialog).findAllByRole("radio");

    await user.click(within(dialog).getByRole("button", { name: "Back" }));
    const compare = await screen.findByRole("dialog", {
      name: "Compare datasets",
    });
    await waitFor(() =>
      expect(
        within(compare).getByRole("button", { name: "Open" }),
      ).toHaveFocus(),
    );
  });
});

describe("Select Base Columns from the datasets list", () => {
  it("takes focus on open and returns it to its opener on Escape", async () => {
    const user = userEvent.setup();
    renderPage(<ListPage />);
    const opener = screen.getByRole("button", { name: "Compare selected" });
    await user.click(opener);

    const dialog = await screen.findByRole("dialog", {
      name: "Select Base Columns",
    });
    await within(dialog).findAllByRole("radio");
    await waitFor(() =>
      expect(dialog.contains(document.activeElement)).toBe(true),
    );

    await user.keyboard("{Escape}");
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(opener).toHaveFocus();
  });
});
