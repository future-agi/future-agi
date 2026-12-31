import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { useAddColumnDrawerStore } from "../../states";

const DATASET = "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11";
const http = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11" }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, post: http.post } };
});
vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ setActionSource: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../Expression/ExpressionColumnDialog", () => ({
  default: () => null,
}));

import AddColumnDrawer from "../AddColumnDrawer";

afterEach(() => {
  cleanup();
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: false }));
  http.post.mockReset();
});

async function renderTextColumnDialog() {
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: true }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddColumnDrawer />
    </QueryClientProvider>,
  );
  await userEvent.setup().click(screen.getByRole("button", { name: "Text" }));
}

describe("Text column fields on a phone", () => {
  it("stacks the name and role fields at the full phone width", async () => {
    await renderTextColumnDialog();

    const roleControl = screen
      .getByRole("combobox", { name: "Role" })
      .closest(".MuiFormControl-root");
    expect(rulesOf(roleControl).base.width).toBe("100%");
    expect(rulesOf(roleControl)["@media(min-width:600px)"].width).toBe("200px");

    const nameControl = screen
      .getByRole("textbox", { name: "Column name" })
      .closest(".MuiFormControl-root");
    const fieldsRow = nameControl.parentElement;
    expect(rulesOf(fieldsRow).base["flex-direction"]).toBe("column");
    expect(
      rulesOf(fieldsRow)["@media(min-width:600px)"]["flex-direction"],
    ).toBe("row");
    expect(rulesOf(nameControl).base.width).toBe("100%");
  });
});

// AddStaticColumnView (futureagi/model_hub/views/develop_dataset.py) stores the
// role with the column: input, expected, metadata, or "none".
describe("Text column role", () => {
  const addNamed = async (name, role) => {
    http.post.mockResolvedValue({
      data: { status: true, result: "Column added successfully" },
    });
    await renderTextColumnDialog();
    const user = userEvent.setup();
    await user.type(screen.getByRole("textbox", { name: "Column name" }), name);
    if (role) {
      await user.click(screen.getByRole("combobox", { name: "Role" }));
      await user.click(screen.getByRole("option", { name: role }));
    }
    await user.click(screen.getByRole("button", { name: "Add Column" }));
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    return http.post.mock.calls[0];
  };

  it("sends the role shown for the column's name", async () => {
    const [url, body] = await addNamed("expected_reply");
    expect(url).toBe(`/model-hub/develops/${DATASET}/add_static_column/`);
    expect(body).toEqual({
      new_column_name: "expected_reply",
      column_type: "text",
      role: "expected",
    });
  });

  it.each([
    ["Metadata", "metadata"],
    ["No role", "none"],
  ])("sends the picked role %s", async (label, role) => {
    const [, body] = await addNamed("expected_reply", label);
    expect(body.role).toBe(role);
  });
});

describe("Text column name", () => {
  it("says a name of only spaces is missing, and does not send it", async () => {
    await renderTextColumnDialog();
    const user = userEvent.setup();
    const name = screen.getByRole("textbox", { name: "Column name" });
    const submit = screen.getByRole("button", { name: "Add Column" });

    await user.type(name, "   ");
    expect(screen.getByText("Column name is required")).toBeInTheDocument();
    expect(submit).toBeDisabled();

    await user.type(name, "notes ");
    expect(screen.queryByText("Column name is required")).toBeNull();
    http.post.mockResolvedValue({ data: { status: true } });
    await user.click(submit);
    await waitFor(() => expect(http.post).toHaveBeenCalledTimes(1));
    expect(http.post.mock.calls[0][1].new_column_name).toBe("notes");
  });
});
