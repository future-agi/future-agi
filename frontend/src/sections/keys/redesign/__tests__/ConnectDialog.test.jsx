import { beforeEach, describe, expect, it, vi } from "vitest";
import { endOfDay } from "date-fns";
import { copyToClipboard } from "src/utils/utils";
import {
  fireEvent,
  screen,
  userEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";
import {
  button,
  createKey,
  creates,
  openForm,
  openPicker,
  renderPage,
} from "./helpers";

vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  copyToClipboard: vi.fn(),
}));
vi.mock("@mui/x-date-pickers/DatePicker", async () => ({
  DatePicker: (await import("./helpers")).FakeDatePicker,
}));

const MACHINE = /Your own machine/;
const OTHER = /Somewhere else/;

beforeEach(() => {
  copyToClipboard.mockReset().mockResolvedValue(true);
});

describe("where the code runs", () => {
  it("offers four choices, two of them not available yet", async () => {
    await renderPage();
    await openPicker();
    const dialog = screen.getByRole("dialog", {
      name: "Connect to Future AGI",
    });
    const choices = within(dialog).getAllByRole("listitem");
    expect(choices.map((choice) => choice.textContent)).toEqual([
      "Your own machineUse the CLI",
      "Cloud or KubernetesSoon",
      "CI pipelineSoon",
      "Somewhere elseCreate an API key",
    ]);
    expect(within(dialog).queryByText(/no key needed/i)).toBeNull();
    expect(button("Close")).toBeInTheDocument();
  });

  it.each([/Cloud or Kubernetes/, /CI pipeline/])(
    "does nothing for %s, by mouse or keyboard",
    async (name) => {
      await renderPage();
      await openPicker();
      const choice = button(name);
      expect(choice).toBeDisabled();
      fireEvent.click(choice);
      fireEvent.keyDown(choice, { key: "Enter" });
      fireEvent.keyDown(choice, { key: " " });
      fireEvent.keyUp(choice, { key: " " });
      expect(screen.getByText("Where does your code run?")).toBeVisible();
    },
  );

  it("skips the unavailable choices with Tab and picks with Enter", async () => {
    const user = userEvent.setup();
    await renderPage();
    await openPicker();
    expect(button(MACHINE)).toHaveFocus();
    await user.tab();
    expect(button(OTHER)).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(screen.getByRole("textbox", { name: /Key name/ })).toHaveFocus();
  });

  it.each([MACHINE, OTHER])(
    "goes back from %s with the typed name kept",
    async (choice) => {
      await renderPage();
      fireEvent.change(await openForm(choice), { target: { value: "Kept" } });
      fireEvent.click(button("Back"));
      expect(button(choice)).toHaveFocus();
      fireEvent.click(button(choice));
      expect(screen.getByRole("textbox", { name: /Key name/ })).toHaveValue(
        "Kept",
      );
    },
  );
});

describe("creating a key", () => {
  it("shows both keys once, with no commands and no way back", async () => {
    const requests = await renderPage();
    await createKey(OTHER);
    expect(creates(requests)).toEqual([{ key_name: "New key" }]);
    expect(screen.getByLabelText("API key")).toHaveValue("demo**********9001");
    expect(screen.getByLabelText("Secret key")).toHaveValue(
      "demo**********9001",
    );
    expect(
      screen.getByLabelText("Secret key").closest(`.${REPLAY_BLOCK_CLASS}`),
    ).not.toBeNull();
    expect(screen.queryByLabelText("Install command")).toBeNull();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();

    fireEvent.click(button("Done"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(await screen.findByText("New key")).toBeInTheDocument();
    await openPicker();
    expect(screen.queryByLabelText("Secret key")).toBeNull();
  });

  it("adds the CLI commands for your own machine", async () => {
    await renderPage();
    await createKey(MACHINE);
    expect(screen.getByLabelText("Install command")).toHaveValue(
      "npm install -g @future-agi/cli",
    );
    expect(screen.getByLabelText("Sign-in command").value).toMatch(
      /^fagi auth login/,
    );
    expect(screen.getByText(/The CLI asks for both keys/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Back" })).toBeNull();
    fireEvent.click(button("Copy Install command"));
    expect(copyToClipboard).toHaveBeenCalledWith(
      "npm install -g @future-agi/cli",
    );
    expect(await screen.findByText("Copied")).toBeVisible();
  });

  it("sends the chosen access and the end of the expiry day", async () => {
    const requests = await renderPage();
    const name = await openForm(OTHER);
    fireEvent.change(name, { target: { value: "Reader" } });
    fireEvent.change(screen.getByLabelText("Expires on (optional)"), {
      target: { value: "2099-01-15" },
    });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Access/ }));
    expect(
      screen.getAllByRole("option").map((option) => option.textContent),
    ).toEqual(["Full access", "Read-only (Observe)", "Run evaluations"]);
    fireEvent.click(
      screen.getByRole("option", { name: "Read-only (Observe)" }),
    );
    fireEvent.click(button("Create key"));
    await screen.findByRole("heading", { name: "API key created" });
    expect(creates(requests)).toEqual([
      {
        key_name: "Reader",
        scope: "observe:read",
        expires_at: endOfDay(new Date(2099, 0, 15)).toISOString(),
      },
    ]);
  });

  it("blocks a past expiry, with the button and with Enter", async () => {
    const requests = await renderPage();
    const name = await openForm(OTHER);
    fireEvent.change(name, { target: { value: "Late" } });
    fireEvent.change(screen.getByLabelText("Expires on (optional)"), {
      target: { value: "2000-01-15" },
    });
    expect(screen.getByText("Choose today or a later date.")).toBeVisible();
    expect(button("Create key")).toBeDisabled();
    fireEvent.submit(name);
    expect(creates(requests)).toEqual([]);
  });

  it("marks a taken name on the field until it is edited", async () => {
    await renderPage();
    const name = await openForm(OTHER);
    fireEvent.change(name, { target: { value: "Checkout production" } });
    fireEvent.click(button("Create key"));
    expect(await screen.findByText(/already exists/)).toBeVisible();
    expect(name).toBeInvalid();
    fireEvent.change(name, { target: { value: "Another" } });
    expect(name).toBeValid();
    expect(screen.queryByText(/already exists/)).toBeNull();
  });

  it("keeps the form when creating fails, and tries again", async () => {
    await renderPage({ state: "create-error" });
    await screen.findByText("Checkout production");
    const name = await openForm(OTHER);
    fireEvent.change(name, { target: { value: "Second try" } });
    fireEvent.click(button("Create key"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't create the key. Try again.",
    );
    expect(name).toHaveValue("Second try");
    fireEvent.click(button("Create key"));
    expect(
      await screen.findByRole("heading", { name: "API key created" }),
    ).toBeVisible();
  });
});

describe("copying a key", () => {
  it("copies the full value and confirms it for a moment", async () => {
    await renderPage();
    await createKey(OTHER);
    fireEvent.click(button("Copy Secret key"));
    expect(copyToClipboard).toHaveBeenCalledWith(
      "demo-secret-key-not-real-9001",
    );
    expect(await screen.findByText("Copied")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(button("Copy API key")).toBeEnabled();
    await waitFor(() => expect(button("Copy Secret key")).toBeVisible(), {
      timeout: 3000,
    });
  });

  it("never says Copied when the copy failed, and selects the key", async () => {
    copyToClipboard.mockResolvedValue(false);
    await renderPage();
    await createKey(OTHER);
    fireEvent.click(button("Copy Secret key"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/Couldn't copy/);
    expect(screen.queryByText("Copied")).toBeNull();
    const field = screen.getByLabelText("Secret key");
    expect(field).toHaveValue("demo-secret-key-not-real-9001");
    expect(field).toHaveFocus();
    expect(field.selectionEnd - field.selectionStart).toBe(field.value.length);

    copyToClipboard.mockResolvedValue(true);
    fireEvent.click(button("Copy Secret key"));
    expect(await screen.findByText("Copied")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
