// Mention ("{{") behaviour of PromptEditor on quill 2 + quill-mention 6.
//
// Written for the react-quill removal: no test drove the real mention module
// before. What PromptEditor does today, and what is pinned here:
//   - the mention source is the one installed by the dropdownOptions effect
//     (it replaces the constructor's source after mount);
//   - typing "{{" plus a term filters dropdownOptions by that term;
//   - selecting an item does NOT insert a quill-mention blot: PromptEditor's
//     onSelect never calls quill-mention's insert callback. It deletes the
//     typed "{{term" and inserts the text "{{value}}" (coloured), which
//     placeEditBolt then turns into a variable; getBlocks restores the text.
import { describe, it, expect, vi } from "vitest";
import { fireEvent, waitFor } from "@testing-library/react";
import { getBlocks } from "./common";
import { mountEditor } from "./test-fixtures/editorHarness";
import { textBlock } from "./test-fixtures/media";

// Module-level so the dropdownOptions effect does not re-run (and replace the
// spied source) on every render.
const OPTIONS = [
  { id: "name", value: "name" },
  { id: "age", value: "age" },
];

const listItems = () =>
  Array.from(document.querySelectorAll(".ql-mention-list-item"));

function typeAtEnd(quill, text) {
  const index = quill.getLength() - 1;
  quill.setSelection(index, 0, "silent");
  quill.insertText(index, text, "user");
  quill.setSelection(index + text.length, 0, "silent");
}

describe("PromptEditor mention", () => {
  it("with mention disabled, {{ asks the source but lists nothing", async () => {
    const { quill } = mountEditor([textBlock("")], {
      dropdownOptions: OPTIONS,
    });
    const mention = quill.getModule("mention");
    expect(mention).toBeTruthy();
    const source = vi.spyOn(mention.options, "source");

    typeAtEnd(quill, "{{na");

    await waitFor(() => expect(source).toHaveBeenCalled());
    expect(source.mock.calls.at(-1)[0]).toBe("na");
    expect(listItems()).toEqual([]);
    expect(getBlocks(quill)).toEqual([{ type: "text", text: "{{na\n" }]);
  });

  it("with mention enabled, {{term lists matching options and selecting one inserts {{value}}", async () => {
    const onPromptChange = vi.fn();
    const { quill } = mountEditor([textBlock("")], {
      mentionEnabled: true,
      dropdownOptions: OPTIONS,
      onPromptChange,
    });
    const mention = quill.getModule("mention");
    expect(mention).toBeTruthy();
    const source = vi.spyOn(mention.options, "source");

    typeAtEnd(quill, "{{na");

    await waitFor(() => expect(source).toHaveBeenCalled());
    expect(source.mock.calls.at(-1)[0]).toBe("na");
    // Only "name" contains "na". The item text is read from textContent or,
    // if quill-mention sets innerText (not implemented by jsdom), from that.
    await waitFor(() =>
      expect(
        listItems().map((li) => (li.textContent || li.innerText || "").trim()),
      ).toEqual(["name"]),
    );

    // quill-mention selects on a primary-button press of a list item; the
    // whole press is fired so the test does not depend on which of these
    // events the installed version listens to.
    const [item] = listItems();
    fireEvent.mouseDown(item, { button: 0 });
    fireEvent.mouseUp(item, { button: 0 });
    fireEvent.click(item, { button: 0 });

    await waitFor(() =>
      expect(getBlocks(quill)).toEqual([{ type: "text", text: "{{name}}\n" }]),
    );
    // getBlocks turns the EditVariable embed back into "}", so the check above
    // passes with or without the chip; check the delta and DOM for it directly.
    expect(
      quill
        .getContents()
        .ops.some(
          (op) =>
            op.insert &&
            typeof op.insert === "object" &&
            op.insert.EditVariable,
        ),
    ).toBe(true);
    expect(quill.root.querySelector(".fi-edit-variable-class")).not.toBeNull();
    expect(onPromptChange).toHaveBeenCalled();
    expect(onPromptChange.mock.calls.at(-1)[0]).toEqual(getBlocks(quill));
    // the inserted text is a plain variable, not a quill-mention blot
    expect(quill.root.querySelector(".mention")).toBeNull();
  });
});
