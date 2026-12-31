// A simulated chat's `Move to dataset`: one row from its own messages, through
// create-dataset-manually and add_rows (AddDataRowsView).
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import AddChatToDatasetDialog from "../AddChatToDatasetDialog";
import { chatCells, chatValues } from "../chatRow";

const h = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), toast: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get, post: h.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.toast(...args),
}));

// ChatMessageSerializer (simulate/serializers/chat_message.py).
const TRANSCRIPT = [
  { role: "user", messages: ["Refund my blender"], content: null },
  { role: "tool", messages: ["refund: ok"], content: null },
  { role: "assistant", messages: ["Refunded.", "Anything else?"] },
  { role: "assistant", messages: [], tool_calls: [{ id: "t" }] },
];
const VALUES = chatValues(TRANSCRIPT);
const CREATE = "/model-hub/develops/create-dataset-manually/";
const rowsUrl = (id) => `/model-hub/develops/${id}/add_rows/`;
const OLD = "11111111-1111-4111-8111-111111111111";

let columns;
beforeEach(() => {
  vi.clearAllMocks();
  columns = [
    { id: "a", name: "Question", data_type: "text" },
    { id: "b", name: "conversation", data_type: "text" },
    { id: "c", name: "notes", data_type: "text" },
  ];
  h.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("dataset/columns/")
        ? { columns }
        : { datasets: [{ dataset_id: OLD, name: "Old chats", kind: "rows" }] },
    },
  }));
  h.post.mockImplementation(async (url) => ({
    data: {
      status: true,
      result: url === CREATE ? { dataset_id: "made-1" } : { message: "ok" },
    },
  }));
});
afterEach(cleanup);

const open = () => {
  const onClose = vi.fn();
  render(<AddChatToDatasetDialog values={VALUES} onClose={onClose} />);
  return onClose;
};
const nameIt = () =>
  fireEvent.change(screen.getByLabelText("Dataset name"), {
    target: { value: "Refund chats" },
  });
const add = () =>
  fireEvent.click(screen.getByRole("button", { name: "Add chat" }));

describe("a chat as a row", () => {
  it("takes the first message, the last reply and every message", () => {
    expect(VALUES).toEqual({
      input: "Refund my blender",
      output: "Refunded.\nAnything else?",
      conversation: {
        turns: [
          { role: "user", content: "Refund my blender" },
          { role: "tool", content: "refund: ok" },
          { role: "assistant", content: "Refunded.\nAnything else?" },
        ],
      },
    });
    expect(chatValues([])).toBeNull();
    expect(chatValues(undefined)).toBeNull();
    expect(chatValues([{ role: "assistant", messages: [""] }])).toBeNull();
  });

  it("writes text and JSON columns as they are stored", () => {
    expect(
      chatCells(VALUES, [
        { name: "input", data_type: "json" },
        { name: "conversation", data_type: "json" },
      ]),
    ).toEqual([
      { column_name: "input", value: '"Refund my blender"' },
      { column_name: "conversation", value: VALUES.conversation },
    ]);
  });
});

describe("Add this chat to a dataset", () => {
  it("creates a dataset and adds the chat as its one row", async () => {
    const onClose = open();
    expect(screen.getByRole("button", { name: "Add chat" })).toBeDisabled();
    nameIt();
    add();

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    const [[createUrl, create], [addUrl, body]] = h.post.mock.calls;
    expect(createUrl).toBe(CREATE);
    expect(create).toMatchObject({
      dataset_name: "Refund chats",
      number_of_rows: 0,
      number_of_columns: 3,
    });
    expect(addUrl).toBe(rowsUrl("made-1"));
    expect(body).toEqual({
      rows: [
        {
          id: expect.any(String),
          cells: [
            { column_name: "input", value: "Refund my blender" },
            { column_name: "output", value: "Refunded.\nAnything else?" },
            { column_name: "conversation", value: VALUES.conversation },
          ],
        },
      ],
    });
    expect(h.toast).toHaveBeenCalledWith("Chat added to Refund chats.", {
      variant: "success",
    });
  });

  it("fills the matching columns of an existing dataset", async () => {
    const onClose = open();
    fireEvent.mouseDown(screen.getByLabelText("Add to"));
    fireEvent.click(await screen.findByRole("option", { name: "Old chats" }));
    expect(
      await screen.findByText(/in Question, conversation\./),
    ).toBeInTheDocument();
    add();

    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    expect(h.post).toHaveBeenCalledOnce();
    const [url, body] = h.post.mock.calls[0];
    expect(url).toBe(rowsUrl(OLD));
    expect(body.rows[0].cells).toEqual([
      { column_name: "Question", value: "Refund my blender" },
      {
        column_name: "conversation",
        value: JSON.stringify(VALUES.conversation),
      },
    ]);
  });

  it("says when a dataset has no column for a chat", async () => {
    columns = [{ id: "c", name: "notes", data_type: "text" }];
    open();
    fireEvent.mouseDown(screen.getByLabelText("Add to"));
    fireEvent.click(await screen.findByRole("option", { name: "Old chats" }));
    expect(
      await screen.findByText(/no input, output or conversation column/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add chat" })).toBeDisabled();
  });

  it("after a failed row says so and adds only that row on the next try", async () => {
    let fail = true;
    const answer = h.post.getMockImplementation();
    h.post.mockImplementation(async (url, body) => {
      if (url !== CREATE && fail)
        // The axios interceptor's rejection of GeneralMethods errors.
        throw { statusCode: 403, status: false, result: "Row limit reached." };
      return answer(url, body);
    });
    const onClose = open();
    nameIt();
    add();
    expect(
      await screen.findByText(
        /Refund chats was created, but the chat is not in it yet\. Row limit reached\./,
      ),
    ).toBeInTheDocument();
    expect(h.toast).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();

    fail = false;
    add();
    await waitFor(() => expect(onClose).toHaveBeenCalledOnce());
    const urls = h.post.mock.calls.map(([url]) => url);
    expect(urls).toEqual([CREATE, rowsUrl("made-1"), rowsUrl("made-1")]);
    // The same row id, so a first try that did arrive is not repeated.
    expect(h.post.mock.calls[1][1].rows[0].id).toBe(
      h.post.mock.calls[2][1].rows[0].id,
    );
  });
});
