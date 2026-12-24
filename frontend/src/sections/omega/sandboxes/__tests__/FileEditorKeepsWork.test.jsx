import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { diffArrays } from "diff";
import { afterEach, describe, expect, it, vi } from "vitest";

import FilesTab from "../detail/FilesTab";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";

vi.mock("diff", async (original) => {
  const actual = await original();
  return { ...actual, diffArrays: vi.fn(actual.diffArrays) };
});

const notFound = (words = "No such file.") =>
  Object.assign(new Error(words), {
    state: "not-found",
    status: 404,
    code: "not_found",
  });

/** A sandbox with real contents: what is written is what the next read gives. */
function filesApi(contents, overrides = {}) {
  const files = new Map(Object.entries(contents));
  let clock = 0;
  const times = new Map();
  const stamp = (path) => {
    clock += 1;
    times.set(path, new Date(1_750_000_000_000 + clock * 1000).toISOString());
    return times.get(path);
  };
  files.forEach((_text, path) => stamp(path));
  let emit = () => {};
  const api = fakeApi({
    listFiles: vi.fn(async () => ({
      path: "",
      entries: [...files].map(([name, text]) => ({ name, size: text.length })),
    })),
    readFile: vi.fn(async (_id, path) => {
      if (!files.has(path)) throw notFound();
      const content = files.get(path);
      return {
        path,
        encoding: "utf8",
        content,
        bytes: content.length,
        truncated: false,
        modifiedAt: times.get(path),
      };
    }),
    writeFile: vi.fn(async (_id, path, content) => {
      files.set(path, content);
      return { path, bytes: content.length, modifiedAt: stamp(path) };
    }),
    watchFiles: vi.fn((_id, options = {}) => {
      emit = (event) => options.onEvent?.(event);
      options.onOpen?.({ attempt: 1, mode: "stream" });
      return { close: vi.fn(), done: new Promise(() => {}) };
    }),
    ...overrides,
  });
  return {
    api,
    files,
    /** Somebody else writes (or, with null, deletes) a file. */
    change(path, content) {
      if (content === null) files.delete(path);
      else files.set(path, content);
      stamp(path);
    },
    announce: (path) =>
      act(async () => emit({ event: "modify", type: "modify", path })),
  };
}

const sandbox = sandboxView();

const clients = [];
const show = (element, options) => {
  const view = renderSandboxes(element, options);
  clients.push(view.queryClient);
  return view;
};
// Each test is an app of its own: signing out clears its unsaved text.
afterEach(() => clients.splice(0).forEach((client) => client.clear()));

/** The Files tab beside another tab, as on the sandbox page. */
function Tabs() {
  const [tab, setTab] = React.useState("files");
  const [state, setState] = React.useState("active");
  return (
    <>
      <button type="button" onClick={() => setTab("files")}>
        Files
      </button>
      <button type="button" onClick={() => setTab("activity")}>
        Activity
      </button>
      <button type="button" onClick={() => setState("hibernated")}>
        Sleep
      </button>
      <button type="button" onClick={() => setState("active")}>
        Wake
      </button>
      {tab === "files" && <FilesTab sandbox={{ ...sandbox, state }} />}
    </>
  );
}

const row = async (name) => {
  const rows = await screen.findAllByTestId("file-entry");
  return rows.find((entry) => entry.dataset.name === name);
};
const openFile = async (name) => fireEvent.click(await row(name));
const type = (value) =>
  fireEvent.change(screen.getByTestId("file-editor"), { target: { value } });
async function edit(name, value) {
  await openFile(name);
  await screen.findByTestId("file-content");
  fireEvent.click(screen.getByTestId("file-edit"));
  type(value);
}
const save = () => fireEvent.click(screen.getByTestId("file-save"));
async function newFile(path) {
  fireEvent.click(screen.getByTestId("new-file"));
  fireEvent.change(screen.getByTestId("new-file-name"), {
    target: { value: path },
  });
  fireEvent.click(screen.getByTestId("new-file-create"));
  await screen.findByTestId("file-editor");
}
const leaving = () => {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
};
/** The next write waits until the test lets it end. */
function holdWrite({ api, files }) {
  const held = {};
  api.writeFile.mockImplementationOnce(
    (_id, path, content) =>
      new Promise((resolve) => {
        held.finish = () =>
          act(async () => {
            files.set(path, content);
            resolve({ path, bytes: content.length });
          });
      }),
  );
  return held;
}
async function rename(name, to) {
  const actions = within((await row(name)).parentElement);
  fireEvent.click(actions.getByTestId("file-actions"));
  fireEvent.click(await screen.findByTestId("file-action-rename"));
  fireEvent.change(await screen.findByTestId("file-name-input"), {
    target: { value: to },
  });
  fireEvent.click(screen.getByTestId("file-name-submit"));
}

describe("text typed in the file editor", () => {
  it("is still there after another file was opened", async () => {
    const { api } = filesApi({ "report.md": "# Report\n", "other.txt": "x\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "# Report\ntwo\nlines\n");
    await openFile("other.txt");
    expect(await screen.findByTestId("file-content")).toHaveTextContent("x");
    const unsaved = screen.getByTestId("files-unsaved");
    expect(unsaved).toHaveTextContent("Not saved yet: report.md");
    fireEvent.click(within(unsaved).getByRole("button", { name: "report.md" }));
    expect(screen.getByTestId("file-editor")).toHaveValue(
      "# Report\ntwo\nlines\n",
    );
    expect(screen.queryByTestId("files-unsaved")).toBeNull();
    expect(api.writeFile).not.toHaveBeenCalled();
  });

  it("is still there after another tab was opened, also for a file that isn't in the sandbox yet", async () => {
    const { api } = filesApi({ "other.txt": "x\n" });
    show(<Tabs />, { api });
    await row("other.txt");
    fireEvent.click(screen.getByTestId("new-file"));
    fireEvent.change(screen.getByTestId("new-file-name"), {
      target: { value: "notes.txt" },
    });
    fireEvent.click(screen.getByTestId("new-file-create"));
    await screen.findByTestId("file-editor");
    type("first idea");
    fireEvent.click(screen.getByRole("button", { name: "Activity" }));
    expect(screen.queryByTestId("file-editor")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(await screen.findByTestId("file-editor")).toHaveValue("first idea");
    save();
    await waitFor(() =>
      expect(api.writeFile).toHaveBeenCalledWith(
        sandbox.id,
        "notes.txt",
        "first idea",
        null,
      ),
    );
    expect(await screen.findByTestId("file-saved")).toBeInTheDocument();
  });

  it("is kept while the sandbox sleeps, and the page says so", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<Tabs />, { api });
    await edit("report.md", "one\ntwo\n");
    fireEvent.click(screen.getByRole("button", { name: "Sleep" }));
    expect(
      screen.getByText(/Your unsaved text in report\.md is kept here too/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Wake" }));
    expect(await screen.findByTestId("file-editor")).toHaveValue("one\ntwo\n");
  });

  it("asks before the window closes only while something is unsaved", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await openFile("report.md");
    await screen.findByTestId("file-content");
    expect(leaving()).toBe(false);
    fireEvent.click(screen.getByTestId("file-edit"));
    expect(leaving()).toBe(false);
    type("one\ntwo\n");
    expect(leaving()).toBe(true);
    save();
    await screen.findByTestId("file-saved");
    expect(leaving()).toBe(false);
  });

  it("doesn't hold up a switch to another workspace, which has already moved the tab there", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    expect(leaving()).toBe(true);
    // What the workspace and company menus do before they load the page again.
    sessionStorage.setItem("workspaceId", "another-workspace");
    try {
      expect(leaving()).toBe(false);
    } finally {
      sessionStorage.removeItem("workspaceId");
    }
  });

  it("belongs to the person who typed it", async () => {
    const signIn = (person) => sessionStorage.setItem("currentUserId", person);
    const goTo = (tab) =>
      fireEvent.click(screen.getByRole("button", { name: tab }));
    signIn("ana");
    const { api } = filesApi({ "report.md": "one\n" });
    show(<Tabs />, { api });
    await edit("report.md", "one\ntwo\n");
    goTo("Activity");
    signIn("ben");
    goTo("Files");
    await openFile("report.md");
    expect(await screen.findByTestId("file-content")).toHaveTextContent(
      /^one$/,
    );
    expect(screen.queryByTestId("file-editor")).toBeNull();
    expect(leaving()).toBe(false);
    goTo("Activity");
    signIn("ana");
    goTo("Files");
    expect(await screen.findByTestId("file-editor")).toHaveValue("one\ntwo\n");
    sessionStorage.removeItem("currentUserId");
  });

  it("stays when another new file has the name of its folder and is dropped", async () => {
    const { api } = filesApi({ "other.txt": "x\n" });
    show(<Tabs />, { api });
    await row("other.txt");
    await newFile("notes/x.txt");
    type("first idea");
    await openFile("other.txt");
    await newFile("notes");
    type("a");
    type("");
    fireEvent.click(await screen.findByText("notes/x.txt"));
    expect(await screen.findByTestId("file-editor")).toHaveValue("first idea");
  });

  it("is discarded by Cancel only after a question", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    fireEvent.click(screen.getByTestId("file-cancel"));
    expect(
      await screen.findByText("Discard your changes to report.md?"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Keep editing" }));
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
    fireEvent.click(screen.getByTestId("file-cancel"));
    fireEvent.click(await screen.findByRole("button", { name: "Discard" }));
    expect(await screen.findByTestId("file-content")).toHaveTextContent("one");
    expect(screen.queryByTestId("file-editor")).toBeNull();
  });

  it("stays when the file can't be read again, and when a save fails", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    api.readFile.mockRejectedValue(new Error("The connection was lost."));
    save();
    expect(await screen.findByTestId("file-save-error")).toHaveTextContent(
      "The connection was lost. Your text is still here.",
    );
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
    expect(api.writeFile).not.toHaveBeenCalled();
  });

  it("is kept, with the reason, when the sandbox itself can't be found", async () => {
    const { api, announce } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    api.readFile.mockRejectedValue(notFound());
    api.get.mockRejectedValue(notFound("Sandbox not found."));
    await announce("report.md");
    save();
    expect(await screen.findByTestId("file-save-error")).toHaveTextContent(
      "Sandbox not found. Your text is still here.",
    );
    expect(screen.queryByTestId("file-changed")).toBeNull();
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
    expect(api.writeFile).not.toHaveBeenCalled();
  });

  it("is kept when the sandbox fell asleep just before Save, and says what to do", async () => {
    const { api } = filesApi({ "report.md": "one\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    api.readFile.mockRejectedValue(
      Object.assign(new Error("Sandbox is hibernated; POST /resume."), {
        status: 409,
        code: "conflict",
        detail: { state: "hibernated" },
      }),
    );
    save();
    expect(await screen.findByTestId("file-save-error")).toHaveTextContent(
      "The sandbox went to sleep. Resume it and save again. Your text is still here.",
    );
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
  });

  it("is there again for a new file in a folder that isn't there yet", async () => {
    const { api } = filesApi({ "other.txt": "x\n" });
    const top = await api.listFiles();
    api.listFiles.mockImplementation(async (_id, path) => {
      if (path) throw notFound();
      return top;
    });
    show(<Tabs />, { api });
    await row("other.txt");
    await newFile("src/app.py");
    type("print(1)");
    fireEvent.click(screen.getByRole("button", { name: "Activity" }));
    fireEvent.click(screen.getByRole("button", { name: "Files" }));
    expect(await screen.findByTestId("file-editor")).toHaveValue("print(1)");
    expect(await screen.findByTestId("files-no-folder")).toHaveTextContent(
      "This is a new folder. It is made when you save your file.",
    );
    expect(screen.queryByText("Sandbox not found")).toBeNull();
  });

  it("goes along when the folder of a new file is renamed", async () => {
    const { api } = filesApi({});
    api.listFiles.mockResolvedValue({
      path: "",
      entries: [{ name: "docs", directory: true }],
    });
    show(<FilesTab sandbox={sandbox} />, { api });
    await row("docs");
    await newFile("docs/new.txt");
    type("first idea");
    await rename("docs", "papers");
    await waitFor(() =>
      expect(screen.getByTestId("file-viewer")).toHaveTextContent(
        "papers/new.txt",
      ),
    );
    expect(screen.getByTestId("file-editor")).toHaveValue("first idea");
    expect(screen.queryByTestId("files-unsaved")).toBeNull();
  });

  it("goes along when the file is renamed", async () => {
    const { api, files } = filesApi({ "report.md": "one\n" });
    api.movePath.mockImplementation(async (_id, from, to) => {
      files.set(to, files.get(from));
      files.delete(from);
      return { from, to };
    });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("report.md", "one\ntwo\n");
    fireEvent.click(screen.getByTestId("file-actions"));
    fireEvent.click(await screen.findByTestId("file-action-rename"));
    fireEvent.change(await screen.findByTestId("file-name-input"), {
      target: { value: "final.md" },
    });
    fireEvent.click(screen.getByTestId("file-name-submit"));
    await waitFor(() =>
      expect(screen.getByTestId("file-viewer")).toHaveTextContent("final.md"),
    );
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
  });

  it("is not mixed up with another text when a file is renamed to its name", async () => {
    const { api } = filesApi({ "a.txt": "a" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await row("a.txt");
    fireEvent.click(screen.getByTestId("new-file"));
    fireEvent.change(screen.getByTestId("new-file-name"), {
      target: { value: "final.txt" },
    });
    fireEvent.click(screen.getByTestId("new-file-create"));
    await screen.findByTestId("file-editor");
    type("typed in the new file");
    await edit("a.txt", "typed in a");
    await rename("a.txt", "final.txt");
    expect(
      await screen.findByText(
        /There is text for final.txt here that is not saved yet/,
      ),
    ).toBeInTheDocument();
    expect(api.movePath).not.toHaveBeenCalled();
    expect(screen.getByTestId("file-editor")).toHaveValue("typed in a");
  });

  it("stays in the file that was opened while another one was being saved", async () => {
    const made = filesApi({ "a.txt": "a", "b.txt": "b" });
    show(<FilesTab sandbox={sandbox} />, { api: made.api });
    const held = holdWrite(made);
    await edit("a.txt", "typed in a");
    save();
    await waitFor(() => expect(made.api.writeFile).toHaveBeenCalled());
    await edit("b.txt", "typed in b");
    await held.finish();
    expect(made.files.get("a.txt")).toBe("typed in a");
    expect(screen.getByLabelText("Contents of b.txt")).toHaveValue(
      "typed in b",
    );
    type("typed in b, and more");
    save();
    await waitFor(() =>
      expect(made.files.get("b.txt")).toBe("typed in b, and more"),
    );
  });

  it("doesn't take its own save for somebody else's change", async () => {
    const made = filesApi({ "a.txt": "a", "b.txt": "b" });
    show(<FilesTab sandbox={sandbox} />, { api: made.api });
    const held = holdWrite(made);
    await edit("a.txt", "typed in a");
    save();
    await waitFor(() => expect(made.api.writeFile).toHaveBeenCalled());
    await openFile("b.txt");
    await screen.findByTestId("file-content");
    await openFile("a.txt");
    await screen.findByTestId("file-editor");
    type("typed in a, and more");
    await held.finish();
    await waitFor(() =>
      expect(made.api.readFile.mock.calls.length).toBeGreaterThan(3),
    );
    expect(screen.queryByTestId("file-changed")).toBeNull();
    save();
    await waitFor(() =>
      expect(made.files.get("a.txt")).toBe("typed in a, and more"),
    );
  });

  it.each(["constructor", "__proto__"])(
    "is kept in a file named %s, like something every object has",
    async (name) => {
      const { api } = filesApi(
        Object.fromEntries([
          [name, "one\n"],
          ["other.txt", "x\n"],
        ]),
      );
      show(<FilesTab sandbox={sandbox} />, { api });
      await openFile(name);
      expect(await screen.findByTestId("file-content")).toHaveTextContent(
        "one",
      );
      fireEvent.click(screen.getByTestId("file-edit"));
      type("one\ntwo\n");
      await openFile("other.txt");
      await screen.findByTestId("file-content");
      await openFile(name);
      expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
    },
  );
});

describe("saving a file that changed in the sandbox meanwhile", () => {
  const BEFORE = "retries=3\nregion=us\n";
  const THEIRS = "retries=10\nregion=us\ntoken_limit=8000\n";
  const MINE = "retries=3\nregion=eu\n";

  async function clash() {
    const made = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api: made.api });
    await edit("config.txt", MINE);
    made.change("config.txt", THEIRS);
    save();
    const notice = await screen.findByTestId("file-changed");
    return { ...made, notice };
  }

  it("writes nothing and shows what changed", async () => {
    const { api, files, notice } = await clash();
    expect(notice).toHaveTextContent(
      "config.txt changed in the sandbox while you were editing it",
    );
    expect(
      within(notice).getByTestId("file-changed-lines").textContent,
    ).toContain("+ token_limit=8000");
    expect(api.writeFile).not.toHaveBeenCalled();
    expect(files.get("config.txt")).toBe(THEIRS);
    expect(screen.getByTestId("file-editor")).toHaveValue(MINE);
  });

  it("can keep both changes", async () => {
    const { files } = await clash();
    fireEvent.click(screen.getByTestId("file-changed-both"));
    const both = "retries=10\nregion=eu\ntoken_limit=8000\n";
    expect(screen.getByTestId("file-editor")).toHaveValue(both);
    expect(screen.queryByTestId("file-changed")).toBeNull();
    expect(files.get("config.txt")).toBe(THEIRS);
    await waitFor(() => expect(screen.getByTestId("file-save")).toBeEnabled());
    save();
    await screen.findByTestId("file-saved");
    expect(files.get("config.txt")).toBe(both);
  });

  it("can replace it, but only the version that was shown", async () => {
    const { files, change } = await clash();
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-overwrite")).toBeEnabled(),
    );
    change("config.txt", "retries=99\n");
    fireEvent.click(screen.getByTestId("file-changed-overwrite"));
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-lines").textContent).toContain(
        "+ retries=99",
      ),
    );
    expect(files.get("config.txt")).toBe("retries=99\n");
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-overwrite")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("file-changed-overwrite"));
    await screen.findByTestId("file-saved");
    expect(files.get("config.txt")).toBe(MINE);
  });

  it("can be dropped for the sandbox's version", async () => {
    const { files } = await clash();
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-theirs")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("file-changed-theirs"));
    await waitFor(() =>
      expect(screen.getByTestId("file-content")).toHaveTextContent(
        "token_limit=8000",
      ),
    );
    expect(files.get("config.txt")).toBe(THEIRS);
  });

  it("is said while typing, when the live watch reports the change", async () => {
    const { api, change, announce } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    change("config.txt", THEIRS);
    await announce("config.txt");
    expect(await screen.findByTestId("file-changed")).toBeInTheDocument();
    expect(screen.getByTestId("file-editor")).toHaveValue(MINE);
  });

  it("is said while typing, when only the list shows the change", async () => {
    const { api, change } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    change("config.txt", THEIRS);
    // What the page does every few seconds where no live events come.
    fireEvent.click(screen.getByTestId("files-refresh"));
    expect(await screen.findByTestId("file-changed")).toBeInTheDocument();
  });

  it("follows the file while nothing was typed", async () => {
    const { api, change, announce } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await openFile("config.txt");
    await screen.findByTestId("file-content");
    fireEvent.click(screen.getByTestId("file-edit"));
    change("config.txt", THEIRS);
    await announce("config.txt");
    await waitFor(() =>
      expect(screen.getByTestId("file-editor")).toHaveValue(THEIRS),
    );
    expect(screen.queryByTestId("file-changed")).toBeNull();
  });

  it("says when the file was deleted, and can save it again", async () => {
    const { api, files, change } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    change("config.txt", null);
    save();
    expect(await screen.findByTestId("file-changed")).toHaveTextContent(
      "config.txt was deleted in the sandbox",
    );
    expect(api.writeFile).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-overwrite")).toBeEnabled(),
    );
    fireEvent.click(screen.getByTestId("file-changed-overwrite"));
    await screen.findByTestId("file-saved");
    expect(files.get("config.txt")).toBe(MINE);
  });

  it("closes a file that was deleted when the typed text is dropped", async () => {
    const { api, change } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    change("config.txt", null);
    save();
    const drop = await screen.findByTestId("file-changed-theirs");
    await waitFor(() => expect(drop).toBeEnabled());
    fireEvent.click(drop);
    expect(screen.queryByTestId("file-viewer")).toBeNull();
    expect(screen.getByText(/Choose a file to read/)).toBeInTheDocument();
  });

  it("doesn't replace a file of the same name that appeared while a new one was typed", async () => {
    const { api, files, change } = filesApi({ "other.txt": "x" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await row("other.txt");
    fireEvent.click(screen.getByTestId("new-file"));
    fireEvent.change(screen.getByTestId("new-file-name"), {
      target: { value: "notes.txt" },
    });
    fireEvent.click(screen.getByTestId("new-file-create"));
    await screen.findByTestId("file-editor");
    type("mine");
    change("notes.txt", "from the agent");
    save();
    expect(await screen.findByTestId("file-changed")).toHaveTextContent(
      "A file named notes.txt was made in the sandbox",
    );
    expect(files.get("notes.txt")).toBe("from the agent");
    expect(api.writeFile).not.toHaveBeenCalled();
  });

  it("keeps what was typed while a save was on its way", async () => {
    let finish;
    const { api } = filesApi({ "config.txt": BEFORE });
    api.writeFile.mockImplementationOnce(
      (_id, path, content) =>
        new Promise((resolve) => {
          finish = () => resolve({ path, bytes: content.length });
        }),
    );
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    save();
    await waitFor(() => expect(api.writeFile).toHaveBeenCalled());
    type(`${MINE}more=1\n`);
    await act(async () => finish());
    await waitFor(() => expect(screen.getByTestId("file-save")).toBeEnabled());
    expect(screen.getByTestId("file-editor")).toHaveValue(`${MINE}more=1\n`);
    expect(screen.getByTestId("file-unsaved")).toBeInTheDocument();
  });

  it("closes the editor once it is saved, without waiting for the rest of the page", async () => {
    const { api, announce } = filesApi({ "config.txt": BEFORE });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("config.txt", MINE);
    // The list of files takes long to come back, as on a busy machine.
    const list = await api.listFiles();
    let answer;
    api.listFiles.mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = () => resolve(list);
        }),
    );
    save();
    await waitFor(() => expect(api.writeFile).toHaveBeenCalled());
    await announce("config.txt");
    await screen.findByTestId("file-saved");
    await waitFor(() =>
      expect(screen.getByTestId("file-content").textContent).toBe(MINE),
    );
    expect(screen.queryByTestId("file-editor")).toBeNull();
    await act(async () => answer());
    expect(screen.queryByTestId("file-editor")).toBeNull();
    expect(screen.getByTestId("file-content").textContent).toBe(MINE);
  });

  it("keeps the text in reach when the file has grown to very many lines", async () => {
    const { api, change } = filesApi({ "ids.csv": "id" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("ids.csv", "id, a note");
    change("ids.csv", Array.from({ length: 200_000 }, (_, n) => n).join("\n"));
    save();
    expect(await screen.findByTestId("file-changed")).toBeInTheDocument();
    expect(screen.getByTestId("file-editor")).toHaveValue("id, a note");
  }, 30_000);

  it("compares nothing while a person types, and joins all of it", async () => {
    const { files } = await clash();
    await waitFor(() =>
      expect(screen.getByTestId("file-changed-both")).toBeEnabled(),
    );
    diffArrays.mockClear();
    type(MINE.replace("eu", "eur"));
    type(MINE.replace("eu", "euro"));
    expect(diffArrays).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("file-changed-both"));
    save();
    await waitFor(() =>
      expect(files.get("config.txt")).toBe(THEIRS.replace("us", "euro")),
    );
  });

  it("joins nothing when the last letters are in a line that changed there too", async () => {
    await clash();
    const both = screen.getByTestId("file-changed-both");
    await waitFor(() => expect(both).toBeEnabled());
    const typed = MINE.replace("3", "7");
    type(typed);
    fireEvent.click(both);
    expect(screen.getByTestId("file-editor")).toHaveValue(typed);
    await waitFor(() =>
      expect(screen.queryByTestId("file-changed-both")).toBeNull(),
    );
    expect(screen.getByTestId("file-changed")).toBeInTheDocument();
  });

  it("can keep both changes in a Windows file that got a line from a program", async () => {
    const { api, files, change } = filesApi({ "win.csv": "1,a\r\n2,b\r\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("win.csv", "1,A\n2,b\n");
    change("win.csv", "1,a\r\n2,b\r\n3,c\n");
    save();
    const both = await screen.findByTestId("file-changed-both");
    await waitFor(() => expect(both).toBeEnabled());
    fireEvent.click(both);
    save();
    await waitFor(() =>
      expect(files.get("win.csv")).toBe("1,A\r\n2,b\r\n3,c\r\n"),
    );
  });

  it("keeps the line ends of a file made on Windows", async () => {
    const { api } = filesApi({ "data.csv": "a,b\r\n1,2\r\n" });
    show(<FilesTab sandbox={sandbox} />, { api });
    await openFile("data.csv");
    await screen.findByTestId("file-content");
    fireEvent.click(screen.getByTestId("file-edit"));
    expect(screen.queryByTestId("file-unsaved")).toBeNull();
    type("a,b\n1,3\n");
    fireEvent.keyDown(screen.getByTestId("file-editor"), {
      key: "s",
      ctrlKey: true,
    });
    await waitFor(() =>
      expect(api.writeFile).toHaveBeenCalledWith(
        sandbox.id,
        "data.csv",
        "a,b\r\n1,3\r\n",
        expect.objectContaining({ content: "a,b\r\n1,2\r\n" }),
      ),
    );
  });
});

describe("two people who save the same file at the same moment", () => {
  const notSaved = () =>
    Object.assign(new Error("The file changed."), {
      status: 412,
      code: "file_changed",
    });

  /**
   * A server that names the version of a file and writes only over that one.
   * `meanwhile` runs between the read and the write of a save.
   */
  function versionedApi(contents, meanwhile) {
    const made = filesApi(contents);
    const { api, files } = made;
    const read = api.readFile.getMockImplementation();
    api.readFile.mockImplementation(async (...args) => {
      const file = await read(...args);
      return { ...file, version: `v:${file.content}` };
    });
    const write = api.writeFile.getMockImplementation();
    api.writeFile.mockImplementation(async (id, path, content, over) => {
      await meanwhile?.(made);
      const there = files.has(path) ? `v:${files.get(path)}` : undefined;
      if (over === null ? there : over.version !== there) throw notSaved();
      return write(id, path, content);
    });
    return made;
  }

  it("shows the change that was faster instead of writing over it", async () => {
    let first = true;
    const { api, files } = versionedApi(
      { "plan.txt": "one\ntwo\n" },
      (made) => {
        if (first) made.change("plan.txt", "ONE\ntwo\n");
        first = false;
      },
    );
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("plan.txt", "one\ntwo\nthree\n");
    save();
    expect(await screen.findByTestId("file-changed")).toBeInTheDocument();
    expect(files.get("plan.txt")).toBe("ONE\ntwo\n");
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\nthree\n");
    expect(screen.queryByTestId("file-save-error")).toBeNull();
    // Both changes are kept with one press, and that one is saved.
    const both = await screen.findByTestId("file-changed-both");
    await waitFor(() => expect(both).toBeEnabled());
    fireEvent.click(both);
    save();
    await screen.findByTestId("file-saved");
    expect(files.get("plan.txt")).toBe("ONE\ntwo\nthree\n");
  });

  it("doesn't write over a file of the same name that was made in that moment", async () => {
    const { api, files } = versionedApi({ "other.txt": "x" }, (made) =>
      made.change("notes.txt", "from the agent"),
    );
    show(<FilesTab sandbox={sandbox} />, { api });
    await row("other.txt");
    await newFile("notes.txt");
    type("mine");
    save();
    expect(await screen.findByTestId("file-changed")).toHaveTextContent(
      "A file named notes.txt was made in the sandbox",
    );
    expect(files.get("notes.txt")).toBe("from the agent");
  });

  it("doesn't bring back a file that was deleted in that moment", async () => {
    const { api, files } = versionedApi({ "plan.txt": "one\n" }, (made) =>
      made.change("plan.txt", null),
    );
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("plan.txt", "one\ntwo\n");
    save();
    expect(await screen.findByTestId("file-changed")).toBeInTheDocument();
    expect(files.has("plan.txt")).toBe(false);
  });

  it("saves over a newer version that the person chose to replace, but not over the one after it", async () => {
    const theirs = ["ONE\n", "uno\n"];
    const { api, files } = versionedApi({ "plan.txt": "one\n" }, (made) => {
      const next = theirs.shift();
      if (next !== undefined) made.change("plan.txt", next);
    });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("plan.txt", "two\n");
    save();
    await screen.findByTestId("file-changed");
    fireEvent.click(screen.getByTestId("file-changed-overwrite"));
    await waitFor(() => expect(api.writeFile).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByTestId("file-save")).toBeEnabled());
    expect(files.get("plan.txt")).toBe("uno\n");
    expect(screen.getByTestId("file-changed")).toBeInTheDocument();
    fireEvent.click(screen.getByTestId("file-changed-overwrite"));
    await screen.findByTestId("file-saved");
    expect(files.get("plan.txt")).toBe("two\n");
  });

  it("starts again when what is there now is still what the text was made from", async () => {
    let first = true;
    const { api, files } = versionedApi({ "plan.txt": "one\n" });
    const write = api.writeFile.getMockImplementation();
    api.writeFile.mockImplementation(async (...args) => {
      // Changed, and changed back before it is read again.
      if (first) {
        first = false;
        throw notSaved();
      }
      return write(...args);
    });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("plan.txt", "one\ntwo\n");
    save();
    await screen.findByTestId("file-saved");
    expect(files.get("plan.txt")).toBe("one\ntwo\n");
    expect(api.writeFile).toHaveBeenCalledTimes(2);
  });

  it("says that it was not saved when the file never holds still", async () => {
    const { api, files } = versionedApi({ "plan.txt": "one\n" });
    api.writeFile.mockImplementation(async () => {
      throw notSaved();
    });
    show(<FilesTab sandbox={sandbox} />, { api });
    await edit("plan.txt", "one\ntwo\n");
    save();
    expect(await screen.findByTestId("file-save-error")).toHaveTextContent(
      "The file keeps changing in the sandbox, so it was not saved. Save again in a moment. Your text is still here.",
    );
    expect(api.writeFile).toHaveBeenCalledTimes(3);
    expect(screen.getByTestId("file-editor")).toHaveValue("one\ntwo\n");
    expect(files.get("plan.txt")).toBe("one\n");
  });
});
