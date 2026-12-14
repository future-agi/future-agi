import React from "react";
import { describe, it, expect } from "vitest";
import { render, screen } from "src/utils/test-utils";

import AttachedFileChip from "../AttachedFileChip";
import UserMessage from "../UserMessage";

describe("AttachedFileChip attachment notices", () => {
  const baseFile = {
    id: "file-1",
    name: "screenshot.png",
    size: 2048,
    content_type: "image/png",
    url: "https://storage.example/screenshot.png",
  };

  it("renders a normal attachment without an error or skipped notice", () => {
    render(<AttachedFileChip file={baseFile} readOnly />);

    expect(screen.getByText("screenshot.png")).toBeInTheDocument();
    expect(screen.queryByText("Could not load")).toBeNull();
    expect(screen.queryByText("Skipped")).toBeNull();
  });

  it("renders a visible notice when load_error is set", () => {
    render(
      <AttachedFileChip file={{ ...baseFile, load_error: true }} readOnly />,
    );

    expect(screen.getByText("screenshot.png")).toBeInTheDocument();
    expect(screen.getByText("Could not load")).toBeInTheDocument();
  });

  it("renders a visible notice when skipped is set", () => {
    render(<AttachedFileChip file={{ ...baseFile, skipped: true }} readOnly />);

    expect(screen.getByText("screenshot.png")).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
  });

  it("surfaces skipped and load_error flags on saved UserMessage chips", () => {
    render(
      <UserMessage
        message={{
          id: "msg-1",
          content: "Check these",
          created_at: "2026-12-13T12:00:00Z",
          files: [
            {
              ...baseFile,
              id: "file-err",
              name: "broken.png",
              load_error: true,
            },
            { ...baseFile, id: "file-skip", name: "extra.png", skipped: true },
          ],
        }}
      />,
    );

    expect(screen.getByText("broken.png")).toBeInTheDocument();
    expect(screen.getByText("Could not load")).toBeInTheDocument();
    expect(screen.getByText("extra.png")).toBeInTheDocument();
    expect(screen.getByText("Skipped")).toBeInTheDocument();
  });
});
