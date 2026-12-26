import React from "react";
import { describe, expect, it, vi } from "vitest";
import PromptEditor from "./PromptEditor";
import { getBlocks } from "./common";
import { mountEditor } from "./test-fixtures/editorHarness";
import { textBlock } from "./test-fixtures/media";

const editor = (ref, props) => (
  <PromptEditor
    ref={ref}
    appliedVariableData={{}}
    openVariableEditor={() => {}}
    setSelectedImage={() => {}}
    placeholder="Type here"
    allowedMediaTypes={["image", "audio", "pdf"]}
    {...props}
  />
);

// The message is saved with whatever the editor reports, so an undo that
// emptied it lost the stored text.
describe("undo in a prompt that was just opened or applied", () => {
  it("does not take away the text the editor opened with", () => {
    const onPromptChange = vi.fn();
    const { quill } = mountEditor([textBlock("Describe {{city}}")], {
      onPromptChange,
    });

    quill.history.undo();
    quill.history.undo();

    expect(getBlocks(quill)).toEqual([
      { type: "text", text: "Describe {{city}}\n" },
    ]);
    expect(onPromptChange).not.toHaveBeenCalled();
  });

  it("goes back to that text after typing right away", () => {
    const { quill } = mountEditor([textBlock("Describe the city")]);

    quill.insertText(17, " in one line", "user");
    quill.history.undo();
    quill.history.undo();

    expect(getBlocks(quill)).toEqual([
      { type: "text", text: "Describe the city\n" },
    ]);
  });

  it("does not take away a stored text that arrives after the editor opened", () => {
    const onPromptChange = vi.fn();
    const { quill, quillRef, rerender } = mountEditor([], { onPromptChange });
    const prompt = [textBlock("Rate {{city}}")];
    rerender(editor(quillRef, { onPromptChange, prompt }));

    quill.history.undo();
    quill.history.undo();

    expect(getBlocks(quill)).toEqual([
      { type: "text", text: "Rate {{city}}\n" },
    ]);
    expect(onPromptChange).not.toHaveBeenCalled();
  });

  it("still brings back the text that an applied one replaced", () => {
    const onPromptChange = vi.fn();
    const { quill, quillRef, rerender } = mountEditor([textBlock("Old")], {
      onPromptChange,
    });
    rerender(editor(quillRef, { onPromptChange, prompt: [textBlock("New")] }));

    quill.history.undo();

    expect(getBlocks(quill)).toEqual([{ type: "text", text: "Old\n" }]);
  });
});

// Each role has its own placeholder, and another placeholder builds the editor
// again. The next key saves what that new editor shows.
describe("another role for a message", () => {
  it.each([
    ["a stored message", [textBlock("Old")], 3, "Old and typed\n"],
    ["a new message", [], 0, " and typed\n"],
  ])("keeps the text typed in %s", (_, stored, at, text) => {
    const onPromptChange = vi.fn();
    const user = "Enter instructions";
    const { quill, quillRef, rerender } = mountEditor(stored, {
      onPromptChange,
      placeholder: user,
    });
    quill.insertText(at, " and typed", "user");
    const prompt = onPromptChange.mock.lastCall[0];
    rerender(editor(quillRef, { onPromptChange, prompt, placeholder: user }));
    rerender(
      editor(quillRef, {
        onPromptChange,
        prompt,
        placeholder: "Enter response",
      }),
    );

    expect(getBlocks(quillRef.current)).toEqual([{ type: "text", text }]);

    quillRef.current.insertText(0, "!", "user");
    expect(onPromptChange).toHaveBeenLastCalledWith([
      { type: "text", text: `!${text}` },
    ]);
  });
});
