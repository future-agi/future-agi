import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import type { MockInstance } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "src/utils/test-utils";

const { default: axios } = await import("src/utils/axios");
const { default: UploadPanel } = await import("../UploadPanel");
const { guessFormat } = await import("../evidence.constants");

const ENV = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "Support line",
};
const IMPORT = "22222222-2222-2222-2222-222222222222";
const IMPORTS_URL = `/simulate/api/harness-environments/${ENV.id}/evidence-imports/`;
const UPLOAD_URL = "/model-hub/develops/create-dataset-from-local-file/";
const PROGRESS_URL = "/model-hub/develops/dataset-creation-progress/d7/";
const PASTED = "User: Refund my order\nAgent: Done.";

// A browser File reads its text; this jsdom's has no text().
const file = (text: string, name: string, type: string) =>
  Object.assign(new File([text], name, { type }), {
    text: async () => text,
  });

const fileInput = () =>
  document.querySelector('input[type="file"]') as HTMLInputElement;

let post: MockInstance;
let get: MockInstance;

beforeEach(() => {
  post = vi
    .spyOn(axios, "post")
    .mockImplementation(async (url: string) =>
      url === IMPORTS_URL ? { data: { id: IMPORT, cases: [] } } : { data: {} },
    );
  get = vi.spyOn(axios, "get");
});

afterEach(() => {
  post.mockRestore();
  get.mockRestore();
});

const renderPanel = (preselected: unknown = null) => {
  const onCreated = vi.fn();
  const onSelectSource = vi.fn();
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <UploadPanel
        env={ENV}
        preselected={preselected as never}
        onCreated={onCreated}
        onSelectSource={onSelectSource}
        footer={document.body}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
  return { onCreated, onSelectSource, client };
};

const paste = (text: string) =>
  fireEvent.change(screen.getByLabelText("Transcript"), {
    target: { value: text },
  });

const toSettings = (n = 1) =>
  fireEvent.click(
    screen.getByRole("button", {
      name: `Continue with ${n} transcript${n === 1 ? "" : "s"}`,
    }),
  );

const create = async (n = 1) =>
  fireEvent.click(
    await screen.findByRole("button", {
      name: `Create ${n} draft${n === 1 ? "" : "s"}`,
    }),
  );

describe("UploadPanel: transcripts", () => {
  it("says what a transcript import replaces and keeps, and which files it takes", () => {
    renderPanel();

    expect(
      screen.getByText(
        "Upload transcripts with Customer: / Agent: lines — personal data is replaced at review",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Emails, phone numbers, card and ID numbers, IP addresses and keys become placeholders. Up to 60,000 characters per import.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Up to 20 files, 500,000 characters each"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Add a transcript" }),
    ).toBeDisabled();
  });

  it("posts a pasted transcript, not called production, then drafts it", async () => {
    const { onCreated } = renderPanel();
    paste(PASTED);
    expect(screen.getByRole("combobox", { name: /^Format/ })).toHaveTextContent(
      "User: / Agent: lines",
    );
    toSettings();
    expect(await screen.findByText("1 transcript")).toBeInTheDocument();
    await create();

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    expect(post.mock.calls[0]).toEqual([
      IMPORTS_URL,
      expect.objectContaining({
        source_kind: "transcript",
        transcripts: [
          { name: "Pasted transcript", format: "text", text: PASTED },
        ],
        production: false,
        goal: "reproduce",
      }),
    ]);
    expect(post.mock.calls[1]).toEqual([
      `${IMPORTS_URL}${IMPORT}/draft/`,
      { all_pending: true },
    ]);
  });

  it("sends production only when the person says so, with the name they gave", async () => {
    renderPanel();
    const messages = '[{"role": "user", "content": "hi"}]';
    paste(messages);
    fireEvent.change(screen.getByLabelText("Name"), {
      target: { value: "Escalation 7" },
    });
    fireEvent.click(screen.getByRole("checkbox", { name: "From production" }));
    toSettings();
    await create();

    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1]).toMatchObject({
      transcripts: [{ name: "Escalation 7", format: "json", text: messages }],
      production: true,
    });
  });

  it("posts uploaded files as one transcript each, with their guessed formats", async () => {
    renderPanel();
    const csv = "role,text\nuser,Where is it?\nassistant,On its way.\n";
    fireEvent.change(fileInput(), {
      target: {
        files: [
          file(csv, "calls.csv", "text/csv"),
          file(PASTED, "chat.txt", "text/plain"),
        ],
      },
    });

    const listed = await screen.findByTestId("transcript-files");
    expect(
      within(listed)
        .getAllByRole("combobox")
        .map((one) => one.textContent),
    ).toEqual(["CSV with role and text", "User: / Agent: lines"]);
    expect(screen.queryByLabelText("Transcript")).toBeNull();
    toSettings(2);
    await create(2);

    await waitFor(() => expect(post).toHaveBeenCalled());
    expect(post.mock.calls[0][1]).toMatchObject({
      transcripts: [
        { name: "calls.csv", format: "csv", text: csv },
        { name: "chat.txt", format: "text", text: PASTED },
      ],
    });
  });

  it("adds dropped files to the ones already there, and removes one", async () => {
    renderPanel();

    fireEvent.change(fileInput(), {
      target: { files: [file(PASTED, "one.txt", "text/plain")] },
    });
    await screen.findByText("one.txt");
    fireEvent.change(fileInput(), {
      target: { files: [file(PASTED, "two.txt", "text/plain")] },
    });
    await screen.findByText("two.txt");
    expect(screen.getByText("one.txt")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove one.txt" }));
    expect(screen.queryByText("one.txt")).toBeNull();
    expect(screen.getByText("two.txt")).toBeInTheDocument();
  });

  it("refuses a wrong-type file in a mixed drop and keeps the others", async () => {
    renderPanel();

    fireEvent.change(fileInput(), {
      target: {
        files: [
          file(PASTED, "chat.txt", "text/plain"),
          file("%PDF-1.7", "notes.pdf", "application/pdf"),
        ],
      },
    });

    const listed = await screen.findByTestId("transcript-files");
    expect(within(listed).getByText("chat.txt")).toBeInTheDocument();
    expect(within(listed).queryByText("notes.pdf")).toBeNull();
    expect(
      screen.getByText("notes.pdf isn't a .json, .txt or .csv file."),
    ).toBeInTheDocument();
  });

  it("shows the line the backend could not read, and Back keeps the text", async () => {
    const message =
      "Transcript 1 (Pasted transcript): Line 2: Unknown speaker 'Boss': use User or Agent.";
    post.mockRejectedValue({
      statusCode: 400,
      error: "transcript_unreadable",
      message,
    });
    const { onCreated } = renderPanel();
    paste("User: hi\nBoss: no");
    toSettings();
    await create();

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(onCreated).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Change selection" }));
    expect(screen.getByLabelText("Transcript")).toHaveValue(
      "User: hi\nBoss: no",
    );
  });

  it("refuses a transcript longer than the backend reads, before sending", () => {
    renderPanel();

    paste(`User: ${"x".repeat(500_000)}`);

    expect(
      screen.getByText("Pasted transcript is longer than 500,000 characters."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Continue with 1 transcript" }),
    ).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });
});

describe("UploadPanel: CSV / JSON", () => {
  it("makes the file a dataset, then hands it to the dataset panel with every row ticked, on a fresh list", async () => {
    post.mockImplementation(async (url: string) =>
      url === UPLOAD_URL
        ? { data: { result: { dataset_id: "d7" } } }
        : { data: {} },
    );
    get.mockImplementation(async (url: string) => {
      if (url === PROGRESS_URL)
        return {
          data: {
            result: {
              is_processing: false,
              is_completed: true,
              is_failed: false,
            },
          },
        };
      throw new Error(`unexpected GET ${url}`);
    });
    const { onSelectSource, client } = renderPanel({ mode: "file" });
    // The dataset list read before the upload, without the new dataset.
    client.setQueryData(["evidence-datasets", ""], []);
    expect(
      screen.getByRole("button", { name: "CSV / JSON", pressed: true }),
    ).toBeInTheDocument();

    fireEvent.change(fileInput(), {
      target: {
        files: [file("message\nRefund me\n", "tickets.csv", "text/csv")],
      },
    });

    await waitFor(() =>
      expect(onSelectSource).toHaveBeenCalledWith("dataset", {
        datasetId: "d7",
        selectedAllRows: true,
      }),
    );
    // The list beside the rows is read again, so it names the new dataset.
    expect(client.getQueryState(["evidence-datasets", ""])?.isInvalidated).toBe(
      true,
    );
    const [url, form] = post.mock.calls[0];
    expect(url).toBe(UPLOAD_URL);
    expect((form as FormData).get("new_dataset_name")).toBe("tickets");
    expect(post.mock.calls.map(([one]) => one)).not.toContain(IMPORTS_URL);
  });

  it("says why a file could not become a dataset, with Retry", async () => {
    post.mockRejectedValue({ statusCode: 400, message: "The file is empty." });
    const { onSelectSource } = renderPanel({ mode: "file" });

    fireEvent.change(fileInput(), {
      target: { files: [file("", "empty.csv", "text/csv")] },
    });

    expect(
      await screen.findByText("Couldn't read this file."),
    ).toBeInTheDocument();
    expect(screen.getByText("The file is empty.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(
      screen.getByText("Choose a CSV or JSON file, or drag & drop it here"),
    ).toBeInTheDocument();
    expect(onSelectSource).not.toHaveBeenCalled();
  });

  it("exits loading and surfaces an error state when processing_status is partial", async () => {
    post.mockImplementation(async (url: string) =>
      url === UPLOAD_URL
        ? { data: { result: { dataset_id: "d7" } } }
        : { data: {} },
    );
    get.mockImplementation(async (url: string) => {
      if (url === PROGRESS_URL)
        return {
          data: {
            result: {
              processing_status: "partial",
              is_processing: false,
              is_completed: false,
              is_failed: false,
              error_message: "3 rows could not be parsed.",
            },
          },
        };
      throw new Error(`unexpected GET ${url}`);
    });
    const { onSelectSource } = renderPanel({ mode: "file" });

    fireEvent.change(fileInput(), {
      target: {
        files: [file("message\nRefund me\n", "partial.csv", "text/csv")],
      },
    });

    expect(
      await screen.findByText("Couldn't read this file."),
    ).toBeInTheDocument();
    expect(screen.getByText("3 rows could not be parsed.")).toBeInTheDocument();
    expect(onSelectSource).not.toHaveBeenCalled();
  });
});

describe("guessFormat", () => {
  it.each([
    ["chat.json", "User: hi", "json"],
    ["calls.CSV", "anything", "csv"],
    ["notes.txt", "[1]", "text"],
    ["", '  {"messages": []}', "json"],
    ["", "﻿Speaker,Message\nuser,hi", "csv"],
    ["", "User: hi, there", "text"],
  ])("%s %j is %s", (name, text, expected) => {
    expect(guessFormat(name, text)).toBe(expected);
  });
});
