import { describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { button, renderPage } from "../../__tests__/helpers";

// The grid lays out by measured width, which jsdom does not have.
vi.mock("src/components/data-table/DataTable", () => ({
  /* eslint-disable react/prop-types */
  default: ({ columns, data, isLoading, emptyContent }) => (
    <div>
      {isLoading && <div role="progressbar" />}
      {!isLoading && data.length === 0 && emptyContent}
      <ul>
        {data.map((row) => (
          <li key={row.id} data-testid="key-row">
            {columns.map((column) => (
              <div key={column.id} data-testid={column.id}>
                {column.cell({ row: { original: row } })}
              </div>
            ))}
          </li>
        ))}
      </ul>
    </div>
  ),
  /* eslint-enable react/prop-types */
}));

const names = () =>
  screen
    .queryAllByTestId("key_name")
    .map((cell) => cell.firstChild.firstChild.textContent);

const pick = (filter, option) => {
  fireEvent.mouseDown(screen.getByRole("combobox", { name: filter }));
  fireEvent.click(screen.getByRole("option", { name: option }));
};

const search = (value) =>
  fireEvent.change(screen.getByRole("textbox", { name: "Search by name" }), {
    target: { value },
  });

const expectNames = (expected) =>
  waitFor(() => expect(names()).toEqual(expected));

const rowOf = (name) => screen.getByText(name).closest("li");

describe("the keys table", () => {
  it("shows the columns the data supports", async () => {
    await renderPage();
    const cells = [...rowOf("Trace dashboard").children];
    expect(cells.map((cell) => cell.dataset.testid)).toEqual([
      "key_name",
      "scope",
      "workspace",
      "created_at",
      "expires_at",
      "status",
      "actions",
    ]);
    expect(cells[0]).toHaveTextContent("demo**********0003");
    expect(cells[1]).toHaveTextContent("Read-only (Observe)");
    expect(cells[2]).toHaveTextContent("Checkout");
    expect(cells[3]).toHaveTextContent("Theo Placeholder");
    expect(cells[4]).toHaveTextContent("Never");
    expect(cells[5]).toHaveTextContent("Active");
    // Disabled and past its expiry: expired says why it stopped.
    expect(rowOf("Conference demo")).toHaveTextContent("Expired");
  });

  it("disables a key after asking", async () => {
    await renderPage();
    fireEvent.click(button("Actions for Checkout staging"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Disable" }));
    fireEvent.click(await screen.findByRole("button", { name: "Disable key" }));
    await waitFor(() =>
      expect(
        within(rowOf("Checkout staging")).getByTestId("status"),
      ).toHaveTextContent("Disabled"),
    );
  });

  it("reaches the row actions by keyboard", async () => {
    const user = userEvent.setup();
    await renderPage();
    button("Actions for Checkout staging").focus();
    await user.keyboard("{Enter}{ArrowDown}{Enter}");
    expect(
      await screen.findByRole("dialog", { name: "Delete key?" }),
    ).toHaveTextContent("Code that uses Checkout staging stops working.");
  });

  it("turns off the actions a key does not allow", async () => {
    await renderPage();
    fireEvent.click(button("Actions for system_org_key"));
    for (const name of ["Disable", "Delete"])
      expect(screen.getByRole("menuitem", { name })).toHaveAttribute(
        "aria-disabled",
        "true",
      );
  });

  it("shows every key as a block on a phone", async () => {
    const before = window.matchMedia;
    window.matchMedia = (query) => ({
      ...before(query),
      matches: /max-width:\s*639/.test(query),
    });
    try {
      await renderPage();
      const items = within(
        screen.getByRole("list", { name: "Keys" }),
      ).getAllByRole("listitem");
      expect(items).toHaveLength(12);
      expect(items[1]).toHaveTextContent(/Checkout staging.*Active/);
      expect(items[1]).toHaveTextContent(/Full access · Checkout.*Expires/);
      expect(button("Actions for Checkout staging")).toBeVisible();
      pick("Status", "Disabled");
      await waitFor(() =>
        expect(screen.queryByText("Checkout staging")).toBeNull(),
      );
    } finally {
      window.matchMedia = before;
    }
  });
});

describe("with the key list as the API serves it today", () => {
  it("shows no filter or column it cannot fill, and sends no such request", async () => {
    const requests = await renderPage({ today: true });
    for (const name of ["Created by", "Status", "Workspace"])
      expect(screen.queryByRole("combobox", { name })).toBeNull();
    const cells = [...rowOf("Trace dashboard").children];
    expect(cells.map((cell) => cell.dataset.testid)).not.toContain("workspace");
    search("bot");
    await expectNames(["Support bot production", "Support bot load test"]);
    expect(requests.at(-1).params).toMatchObject({
      search: "bot",
      created_by: null,
      status: null,
      workspace: null,
    });
  });
});

describe("filters", () => {
  it("searches by name", async () => {
    await renderPage();
    search("bot");
    await expectNames(["Support bot production", "Support bot load test"]);
  });

  it("filters by creator", async () => {
    await renderPage();
    pick("Created by", "Ada Example");
    await expectNames([
      "Support bot production",
      "Support bot load test",
      "Notebook experiments with a deliberately long key name",
    ]);
  });

  it.each([
    [
      "Disabled",
      [
        "Support bot load test",
        "Notebook experiments with a deliberately long key name",
      ],
    ],
    ["Expired", ["Mira laptop", "Conference demo"]],
  ])("filters by status %s", async (status, expected) => {
    await renderPage();
    pick("Status", status);
    await expectNames(expected);
  });

  it("filters by workspace, organization keys included", async () => {
    await renderPage();
    pick("Workspace", "Checkout");
    await expectNames([
      "Checkout production",
      "Checkout staging",
      "Trace dashboard",
    ]);
    pick("Workspace", "Organization");
    await expectNames(["system_org_key"]);
  });

  it("combines all four, then clears them together", async () => {
    const requests = await renderPage();
    expect(screen.queryByRole("button", { name: "Clear" })).toBeNull();
    search("bot");
    pick("Created by", "Ada Example");
    pick("Workspace", "Support bot");
    await expectNames(["Support bot production", "Support bot load test"]);
    pick("Status", "Disabled");
    await expectNames(["Support bot load test"]);
    expect(requests.at(-1).params).toMatchObject({
      search: "bot",
      created_by: "person-3",
      status: "disabled",
      workspace: "ws-support",
      current_page_index: 0,
    });
    fireEvent.click(button("Clear"));
    await waitFor(() => expect(names()).toHaveLength(12));
    expect(screen.getByRole("textbox", { name: "Search by name" })).toHaveValue(
      "",
    );
  });
});

describe("states", () => {
  it("names the kind of every key that is not a personal one", async () => {
    await renderPage();
    expect(rowOf("system_org_key")).toHaveTextContent("System key");
    expect(rowOf("Editor assistant")).toHaveTextContent("MCP key");
  });

  it("shows a placeholder while the list loads", async () => {
    await renderPage({ state: "loading" });
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByText("No API keys yet")).toBeNull();
  });

  it("offers one create button when there are no keys", async () => {
    await renderPage({ state: "empty" });
    expect(await screen.findByText("No API keys yet")).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Status" })).toBeNull();
    expect(
      screen.getAllByRole("button", { name: "Create API key" }),
    ).toHaveLength(1);
  });

  it("clears the filters from an empty result", async () => {
    await renderPage();
    search("nothing");
    expect(
      await screen.findByText("No keys match these filters"),
    ).toBeVisible();
    fireEvent.click(button("Clear filters"));
    await waitFor(() => expect(names()).toHaveLength(12));
  });

  it("loads the list again after a failure", async () => {
    await renderPage({ state: "error" });
    expect(await screen.findByText("Couldn't load keys")).toBeVisible();
    fireEvent.click(button("Retry"));
    await waitFor(() => expect(names()).toHaveLength(12));
  });
});
