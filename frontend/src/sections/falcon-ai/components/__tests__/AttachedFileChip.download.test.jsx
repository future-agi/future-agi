import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import axiosInstance from "src/utils/axios";

import AttachedFileChip from "../AttachedFileChip";
import ChatInput from "../ChatInput";

vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: vi.fn(),
}));

const file = {
  id: "3f0c6a52-6f0e-4a53-9f3b-0d5c2f1b7a10",
  name: "orders.csv",
  size: 2048,
  content_type: "text/csv",
  url: "/falcon-ai/files/3f0c6a52-6f0e-4a53-9f3b-0d5c2f1b7a10/",
};

describe("a click on an attachment", () => {
  let saved;
  let opened;

  beforeEach(() => {
    saved = [];
    URL.createObjectURL = vi.fn(() => "blob:orders");
    URL.revokeObjectURL = vi.fn();
    opened = vi.spyOn(window, "open").mockReturnValue(null);
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(
      function click() {
        saved.push([this.getAttribute("href"), this.download]);
      },
    );
  });

  afterEach(() => vi.restoreAllMocks());

  it.each([
    ["the address of the API", file.url],
    ["an address of the storage, as old messages have", "https://s.test/a.csv"],
  ])("downloads the file through the API, with %s", async (_, url) => {
    const blob = new Blob(["id\n1"]);
    const get = vi
      .spyOn(axiosInstance, "get")
      .mockResolvedValue({ data: blob });
    render(<AttachedFileChip file={{ ...file, url }} readOnly />);

    await userEvent.click(screen.getByText("orders.csv"));

    await waitFor(() => expect(saved).toEqual([["blob:orders", "orders.csv"]]));
    expect(get).toHaveBeenCalledExactlyOnceWith(file.url, {
      responseType: "blob",
    });
    expect(URL.createObjectURL).toHaveBeenCalledWith(blob);
    expect(opened).not.toHaveBeenCalled();
  });

  it("says so when the file cannot be downloaded", async () => {
    vi.spyOn(axiosInstance, "get").mockRejectedValue(new Error("404"));
    render(<AttachedFileChip file={file} readOnly />);

    await userEvent.click(screen.getByText("orders.csv"));

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Could not download the file. Please try again.",
        { variant: "error" },
      ),
    );
    expect(saved).toEqual([]);
  });
});

it("the file picker offers only what the server takes", () => {
  const { container } = render(<ChatInput onSend={() => {}} />);
  const offered = container
    .querySelector('input[type="file"]')
    .accept.split(",");
  expect(offered).toContain(".csv");
  expect(offered).not.toContain(".html");
});
