import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import {
  ACTIVE_IMAGE_WORLD_STORAGE_KEY,
  getImageWorld,
  inspectImageWorld,
} from "src/api/simulate-environments/containerImageWorlds";
import ContainerImageForm from "../starts/ContainerImageForm";

vi.mock("src/api/simulate-environments/containerImageWorlds", async (orig) => ({
  ...(await orig<object>()),
  inspectImageWorld: vi.fn(),
  getImageWorld: vi.fn(),
  reviewImageWorld: vi.fn(),
  buildImageWorld: vi.fn(),
}));

const IMAGE = `ghcr.io/acme/returns-desk@sha256:${"0123456789abcdef".repeat(4)}`;
const WORLD = {
  id: "img-world-1",
  name: "returns_desk",
  image_ref: IMAGE,
  runtime: "mysql_rest",
  status: "inspected",
  tables: [],
  tools: [],
  personal_data: [],
  relationships: [],
  reviews: {},
};
const TIMED_OUT = {
  error: "inspection_timeout",
  message: "It took too long.",
  statusCode: 504,
};
const NEEDS_LOGIN = {
  error: "private_registry_auth_required",
  message: "401 from the registry.",
  statusCode: 400,
};

const inspectMock = vi.mocked(inspectImageWorld);
const activeId = () => sessionStorage.getItem(ACTIVE_IMAGE_WORLD_STORAGE_KEY);
const field = (name: string) => screen.getByLabelText(name);
// Icons aren't registered here, so a button's name starts with its icon's placeholder.
const button = (label: string) =>
  screen.getByRole("button", { name: (name) => name.endsWith(label) });
const type = (name: string, value: string) =>
  fireEvent.change(field(name), { target: { value } });
const press = async (name: string) => {
  await waitFor(() => expect(button(name)).toBeEnabled());
  fireEvent.click(button(name));
};
const settle = () =>
  act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
  });

function renderForm(props: { initialWorldName?: string } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const onBusyChange = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <ContainerImageForm onBusyChange={onBusyChange} {...props} />
    </QueryClientProvider>,
  );
  return { client, onBusyChange, unmount: view.unmount };
}

beforeEach(() => {
  sessionStorage.clear();
  inspectMock.mockReset();
  vi.mocked(getImageWorld).mockReset();
});

describe("ContainerImageForm", () => {
  it("says a prefilled name is wrong before it is touched", async () => {
    renderForm({ initialWorldName: "Returns Desk" });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Use lowercase letters, numbers, and underscores, starting with a letter (e.g. returns_desk).",
    );
    type("Image", IMAGE);
    await settle();
    expect(button("Inspect image")).toBeDisabled();
    expect(
      screen.getByText(/^Fix the world name format before building/),
    ).toBeInTheDocument();
  });

  it("doesn't call an emptied image wrong, and still can't inspect it", async () => {
    renderForm();
    type("Image", "not an image");
    expect(await screen.findByRole("alert")).toBeInTheDocument();
    type("Image", "   ");
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    expect(field("Image")).toHaveAttribute("aria-invalid", "false");
    expect(button("Inspect image")).toBeDisabled();
  });

  it("clears a refusal when the image changes but not when the name does", async () => {
    inspectMock.mockRejectedValue(TIMED_OUT);
    renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    expect(await screen.findByText("Inspection timed out")).toBeInTheDocument();
    expect(activeId()).toBeNull();

    type("World name (optional)", "Bad Name");
    await settle();
    expect(screen.getByText("Inspection timed out")).toBeInTheDocument();
    // Retrying with a name that can't be used sends nothing.
    fireEvent.click(button("Try again"));
    await settle();
    expect(inspectMock).toHaveBeenCalledTimes(1);

    type("Image", "ghcr.io/acme/returns-desk:v2");
    await waitFor(() =>
      expect(screen.queryByText("Inspection timed out")).toBeNull(),
    );
  });

  it("drops the earlier inspection when a new one fails", async () => {
    inspectMock.mockResolvedValueOnce(WORLD).mockRejectedValueOnce(TIMED_OUT);
    renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    expect(await screen.findByText("2. Tables (0)")).toBeInTheDocument();
    expect(activeId()).toBe("img-world-1");

    await press("Inspect again");
    expect(await screen.findByText("Inspection timed out")).toBeInTheDocument();
    expect(screen.queryByText("2. Tables (0)")).toBeNull();
    expect(activeId()).toBeNull();
  });

  it("forgets the registry login after a failure and never keeps it with the request", async () => {
    inspectMock
      .mockRejectedValueOnce(NEEDS_LOGIN)
      .mockRejectedValueOnce(NEEDS_LOGIN);
    const { client } = renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    await screen.findByText("Private registry — read-only access required");
    type("Registry username", " ci-bot ");
    type("Read-only token", " typed-token ");
    await press("Retry with read-only access");
    await waitFor(() => expect(inspectMock).toHaveBeenCalledTimes(2));
    expect(inspectMock.mock.calls[1][0]).toMatchObject({
      registry_auth: { username: "ci-bot", token: "typed-token" },
    });
    await waitFor(() => expect(field("Read-only token")).toHaveValue(""));
    expect(field("Registry username")).toHaveValue("");
    const kept = JSON.stringify(
      client
        .getMutationCache()
        .getAll()
        .map(({ state }) => state),
    );
    expect(kept).not.toContain("typed-token");
    expect(kept).not.toContain("ci-bot");
  });

  it("continues from an inspection that finished after the person left", async () => {
    let answer: (world: typeof WORLD) => void = () => {};
    inspectMock.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    await waitFor(() => expect(inspectMock).toHaveBeenCalled());
    unmount();
    answer(WORLD);
    await settle();
    expect(activeId()).toBe("img-world-1");
  });

  it("reports busy while it inspects and frees the drawer afterwards", async () => {
    let answer: (world: typeof WORLD) => void = () => {};
    inspectMock.mockReturnValueOnce(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const { onBusyChange } = renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(true));
    expect(field("Image")).toBeDisabled();
    answer(WORLD);
    await waitFor(() => expect(onBusyChange).toHaveBeenLastCalledWith(false));
    expect(field("Image")).toBeEnabled();
  });

  it("fills a supplied file, drops the old inspection and sends the file", async () => {
    inspectMock.mockResolvedValue(WORLD);
    renderForm();
    type("Image", IMAGE);
    await press("Inspect image");
    await screen.findByText("2. Tables (0)");

    fireEvent.click(button("Supply OpenAPI, schema, or MCP tools (optional)"));
    const text = "CREATE TABLE t (id int);";
    const file = new File([text], "schema.sql");
    file.text = () => Promise.resolve(text);
    fireEvent.change(field("Upload SQL schema dump"), {
      target: { files: [file] },
    });
    await waitFor(() => expect(field("Supplied SQL schema")).toHaveValue(text));
    await waitFor(() => expect(screen.queryByText("2. Tables (0)")).toBeNull());

    await press("Inspect image");
    await waitFor(() => expect(inspectMock).toHaveBeenCalledTimes(2));
    expect(inspectMock.mock.calls[1][0]).toMatchObject({ schema_sql: text });
  });

  it("keeps what was typed in a section that is closed and opened again", async () => {
    renderForm();
    const section = "Private registry credentials (read-only)";
    fireEvent.click(button(section));
    type("Registry username", "ci-bot");
    fireEvent.click(button(section));
    await waitFor(() =>
      expect(screen.queryByLabelText("Registry username")).toBeNull(),
    );
    fireEvent.click(button(section));
    expect(field("Registry username")).toHaveValue("ci-bot");
  });

  it("starts a new digest with the name and runtime but nothing else", async () => {
    inspectMock.mockResolvedValue({ ...WORLD, status: "published" });
    renderForm();
    type("Image", IMAGE);
    fireEvent.click(button("Supply OpenAPI, schema, or MCP tools (optional)"));
    type("Supplied MCP tools", '{"tools": []}');
    await press("Inspect image");
    await press("Re-inspect a new digest");

    await waitFor(() => expect(field("Image")).toHaveValue(""));
    expect(field("World name (optional)")).toHaveValue("returns_desk");
    expect(screen.getByRole("combobox", { name: "Runtime" })).toHaveTextContent(
      "MySQL database + REST API",
    );
    expect(activeId()).toBeNull();
    await waitFor(() =>
      expect(screen.queryByLabelText("Supplied MCP tools")).toBeNull(),
    );
    fireEvent.click(button("Supply OpenAPI, schema, or MCP tools (optional)"));
    expect(field("Supplied MCP tools")).toHaveValue("");
    expect(button("Inspect image")).toBeDisabled();
  });
});
