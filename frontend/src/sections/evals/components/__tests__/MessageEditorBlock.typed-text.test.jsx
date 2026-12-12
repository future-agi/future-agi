import React from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { act } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import Quill from "src/utils/quillHtmlExport";
import { installRangePolyfill } from "src/components/PromptCards/test-fixtures/editorHarness";
import MessageEditorBlock from "../MessageEditorBlock";

// The block with the real Quill editor, kept by a parent that stores every
// text the block reports, the way an autosave reads it.
const mount = (initial = "") => {
  const reported = vi.fn();
  const latest = { current: initial };
  function Parent() {
    const [content, set] = React.useState(initial);
    latest.current = content;
    return (
      <MessageEditorBlock
        content={content}
        onContentChange={(text) => {
          reported(text);
          set(text);
        }}
      />
    );
  }
  render(<Parent />);
  const quill = Quill.find(document.querySelector(".ql-container"));
  return { quill, reported, latest };
};

const typeAtEnd = (quill, text) =>
  act(() => {
    quill.insertText(quill.getLength() - 1, text, "user");
  });

describe("MessageEditorBlock keeps the text exactly as typed", () => {
  beforeEach(() => {
    installRangePolyfill();
  });

  it("reports typed text without the editor's own closing line break", () => {
    const { quill, reported, latest } = mount();
    typeAtEnd(quill, "Judge the reply");
    expect(reported).toHaveBeenLastCalledWith("Judge the reply");
    expect(latest.current).toBe("Judge the reply");
  });

  it("does not grow the text when it is typed into twice", () => {
    const { quill, reported, latest } = mount();
    typeAtEnd(quill, "Judge");
    typeAtEnd(quill, " the reply");
    expect(reported).toHaveBeenLastCalledWith("Judge the reply");
    expect(latest.current).toBe("Judge the reply");
    typeAtEnd(quill, "!");
    expect(latest.current).toBe("Judge the reply!");
  });

  it("keeps a blank last line the person typed on purpose", () => {
    const { quill, latest } = mount();
    typeAtEnd(quill, "Judge the reply");
    typeAtEnd(quill, "\n");
    expect(latest.current).toBe("Judge the reply\n");
    typeAtEnd(quill, "\n");
    expect(latest.current).toBe("Judge the reply\n\n");
  });

  it("does not report saved text back as a change", () => {
    const { reported, latest } = mount("Saved prompt");
    expect(reported).not.toHaveBeenCalled();
    expect(latest.current).toBe("Saved prompt");
  });
});
