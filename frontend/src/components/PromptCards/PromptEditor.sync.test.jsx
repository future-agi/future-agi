import React from "react";
import { describe, it, expect, vi } from "vitest";
import PromptEditor from "./PromptEditor";
import { getBlocks } from "./common";
import { mountEditor } from "./test-fixtures/editorHarness";
import { textBlock } from "./test-fixtures/media";

describe("PromptEditor controlled prop sync", () => {
  it("syncs async-loaded prompt props without echoing a spurious onPromptChange", () => {
    const onPromptChange = vi.fn();
    const { quill, quillRef, rerender } = mountEditor([], { onPromptChange });

    expect(onPromptChange).not.toHaveBeenCalled();

    rerender(
      <PromptEditor
        ref={quillRef}
        prompt={[textBlock("Check {{input}}")]}
        onPromptChange={onPromptChange}
        appliedVariableData={{}}
        openVariableEditor={() => {}}
        setSelectedImage={() => {}}
        placeholder="Type here"
        allowedMediaTypes={["image", "audio", "pdf"]}
      />,
    );

    expect(getBlocks(quill)).toEqual([
      { type: "text", text: "Check {{input}}\n" },
    ]);
    expect(onPromptChange).not.toHaveBeenCalled();

    rerender(
      <PromptEditor
        ref={quillRef}
        prompt={[textBlock("Revised {{output}}")]}
        onPromptChange={onPromptChange}
        appliedVariableData={{}}
        openVariableEditor={() => {}}
        setSelectedImage={() => {}}
        placeholder="Type here"
        allowedMediaTypes={["image", "audio", "pdf"]}
      />,
    );

    expect(getBlocks(quill)).toEqual([
      { type: "text", text: "Revised {{output}}\n" },
    ]);
    expect(onPromptChange).not.toHaveBeenCalled();

    quill.insertText(quill.getLength() - 1, "!", "user");
    expect(onPromptChange).toHaveBeenCalledTimes(1);
    expect(onPromptChange).toHaveBeenLastCalledWith([
      { type: "text", text: "Revised {{output}}!\n" },
    ]);
  });
});
