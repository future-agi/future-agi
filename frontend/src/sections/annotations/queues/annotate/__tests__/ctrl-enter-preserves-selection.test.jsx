import PropTypes from "prop-types";
import { useRef } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import LabelInput from "../label-input";
import LabelPanel from "../label-panel";
import useKeyboardShortcuts from "../use-keyboard-shortcuts";

function MockIconify({ icon }) {
  return <span data-testid="iconify" data-icon={icon} />;
}

MockIconify.propTypes = {
  icon: PropTypes.string,
};

function MockCellMarkdown({ text }) {
  return <div>{text}</div>;
}

MockCellMarkdown.propTypes = {
  text: PropTypes.string,
};

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({
  default: MockIconify,
}));

vi.mock("src/sections/common/CellMarkdown", () => ({
  default: MockCellMarkdown,
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useItemAnnotations: () => ({ data: [] }),
}));

vi.mock("src/utils/format-time", () => ({
  fDateTime: () => "Jan 1, 2025 12:00",
  fToNowStrict: () => "5 minutes ago",
}));

const EMPTY_ANNOTATIONS = [];

function AnnotationHarness({
  labels,
  annotations = EMPTY_ANNOTATIONS,
  onSubmit,
}) {
  const panelRef = useRef(null);
  useKeyboardShortcuts({
    onSubmit: () => panelRef.current?.submit(),
  });
  return (
    <LabelPanel
      ref={panelRef}
      labels={labels}
      annotations={annotations}
      queueId="queue-1"
      itemId="item-1"
      detailItemId="item-1"
      onSubmit={onSubmit}
    />
  );
}

AnnotationHarness.propTypes = {
  labels: PropTypes.array.isRequired,
  annotations: PropTypes.array,
  onSubmit: PropTypes.func.isRequired,
};

function ShortcutTextHarness({ onSubmit, onCommentSubmit }) {
  useKeyboardShortcuts({ onSubmit });
  return (
    <>
      <textarea aria-label="Plain notes" />
      <textarea
        aria-label="Discussion comment"
        onKeyDown={(event) => {
          if ((event.metaKey || event.ctrlKey) && event.key === "Enter") {
            event.preventDefault();
            onCommentSubmit();
          }
        }}
      />
    </>
  );
}

ShortcutTextHarness.propTypes = {
  onSubmit: PropTypes.func.isRequired,
  onCommentSubmit: PropTypes.func.isRequired,
};

const CAT_SINGLE = {
  id: "ql-cat-single",
  label_id: "cat-single",
  name: "Category",
  type: "categorical",
  settings: {
    options: ["Option 1", "Option 2", "Option 3"],
    multi_choice: false,
  },
};

const CAT_MULTI = {
  id: "ql-cat-multi",
  label_id: "cat-multi",
  name: "Tags",
  type: "categorical",
  settings: { options: ["Tag 1", "Tag 2", "Tag 3"], multi_choice: true },
};

const STAR_LABEL = {
  id: "ql-stars-1",
  label_id: "stars-1",
  name: "Politeness",
  type: "star",
  settings: { no_of_stars: 5 },
};

const THUMBS_LABEL = {
  id: "ql-thumbs-1",
  label_id: "thumbs-1",
  name: "Helpful",
  type: "thumbs_up_down",
  settings: {},
};

const NUMERIC_BTN_LABEL = {
  id: "ql-num-btn",
  label_id: "num-btn",
  name: "Score",
  type: "numeric",
  settings: { min: 0, max: 3, step: 1, display_type: "button" },
};

const TEXT_LABEL = {
  id: "ql-text-1",
  label_id: "text-1",
  name: "Rationale",
  type: "text",
  settings: { placeholder: "Write rationale..." },
};

function starButtons() {
  return screen
    .getAllByTestId("iconify")
    .filter((el) => el.getAttribute("data-icon")?.startsWith("solar:star-"))
    .map((el) => el.closest(".MuiButtonBase-root"));
}

describe("Annotation Ctrl/Cmd+Enter preserves selected answer", () => {
  let originalScrollIntoView;

  beforeEach(() => {
    originalScrollIntoView = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = vi.fn();
  });

  afterEach(() => {
    Element.prototype.scrollIntoView = originalScrollIntoView;
    vi.clearAllMocks();
  });

  it.each([
    ["Ctrl+Enter", { ctrlKey: true }],
    ["Cmd+Enter", { metaKey: true }],
  ])(
    "category keyboard Tab -> 2 -> %s submits Option 2, not focused Option 1",
    async (_combo, modifier) => {
      const onSubmit = vi.fn();
      render(<AnnotationHarness labels={[CAT_SINGLE]} onSubmit={onSubmit} />);

      const option1 = screen
        .getByText("Option 1")
        .closest(".MuiButtonBase-root");
      fireEvent.keyDown(document.body, { key: "Tab" });
      await waitFor(() => expect(document.activeElement).toBe(option1));

      fireEvent.keyDown(option1, { key: "2" });
      fireEvent.keyDown(option1, { key: "Enter", ...modifier });
      fireEvent.keyUp(option1, { key: "Enter", ...modifier });

      expect(onSubmit).toHaveBeenCalledTimes(1);
      expect(onSubmit.mock.calls[0][0].annotations).toEqual([
        { label_id: "cat-single", value: { selected: ["Option 2"] } },
      ]);
    },
  );

  it.each([
    ["Ctrl+Enter", { ctrlKey: true }],
    ["Cmd+Enter", { metaKey: true }],
  ])(
    "category mouse click -> %s keeps the clicked option selected",
    (_combo, modifier) => {
      const onSubmit = vi.fn();
      const { unmount } = render(
        <AnnotationHarness labels={[CAT_SINGLE]} onSubmit={onSubmit} />,
      );

      const option2 = screen
        .getByText("Option 2")
        .closest(".MuiButtonBase-root");
      fireEvent.click(option2);
      option2.focus();
      fireEvent.keyDown(option2, { key: "Enter", ...modifier });
      fireEvent.keyUp(option2, { key: "Enter", ...modifier });

      expect(onSubmit).toHaveBeenCalledTimes(1);
      expect(onSubmit.mock.calls[0][0].annotations).toEqual([
        { label_id: "cat-single", value: { selected: ["Option 2"] } },
      ]);

      // Clicking directly on the inner radio input leaves focus on the input.
      unmount();
      onSubmit.mockClear();
      render(<AnnotationHarness labels={[CAT_SINGLE]} onSubmit={onSubmit} />);
      const radioOption2 = screen
        .getByText("Option 2")
        .closest(".MuiButtonBase-root");
      const radioInput = radioOption2.querySelector('input[type="radio"]');
      fireEvent.click(radioInput);
      radioInput.focus();
      fireEvent.keyDown(radioInput, { key: "Enter", ...modifier });
      fireEvent.keyUp(radioInput, { key: "Enter", ...modifier });

      expect(onSubmit).toHaveBeenCalledTimes(1);
      expect(onSubmit.mock.calls[0][0].annotations).toEqual([
        { label_id: "cat-single", value: { selected: ["Option 2"] } },
      ]);
    },
  );

  it("multi-choice category keyboard 2 and mouse click + Ctrl/Cmd+Enter keep selections intact", async () => {
    const onSubmit = vi.fn();
    const { unmount } = render(
      <AnnotationHarness labels={[CAT_MULTI]} onSubmit={onSubmit} />,
    );

    const tag1 = screen.getByText("Tag 1").closest(".MuiButtonBase-root");
    fireEvent.keyDown(document.body, { key: "Tab" });
    await waitFor(() => expect(document.activeElement).toBe(tag1));

    fireEvent.keyDown(tag1, { key: "2" });
    fireEvent.keyDown(tag1, { key: "Enter", ctrlKey: true });
    fireEvent.keyUp(tag1, { key: "Enter", ctrlKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "cat-multi", value: { selected: ["Tag 2"] } },
    ]);

    unmount();
    onSubmit.mockClear();
    render(<AnnotationHarness labels={[CAT_MULTI]} onSubmit={onSubmit} />);

    const clickTag1 = screen.getByText("Tag 1").closest(".MuiButtonBase-root");
    const clickTag2 = screen.getByText("Tag 2").closest(".MuiButtonBase-root");
    fireEvent.click(clickTag1);
    fireEvent.click(clickTag2);
    clickTag2.focus();
    fireEvent.keyDown(clickTag2, { key: "Enter", metaKey: true });
    fireEvent.keyUp(clickTag2, { key: "Enter", metaKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "cat-multi", value: { selected: ["Tag 1", "Tag 2"] } },
    ]);
  });

  it("stars keyboard 4 with star 1 focused and mouse click + Ctrl/Cmd+Enter save 4 stars", async () => {
    const onSubmit = vi.fn();
    const { unmount } = render(
      <AnnotationHarness labels={[STAR_LABEL]} onSubmit={onSubmit} />,
    );

    const stars = starButtons();
    fireEvent.keyDown(document.body, { key: "Tab" });
    await waitFor(() => expect(document.activeElement).toBe(stars[0]));

    fireEvent.keyDown(stars[0], { key: "4" });
    fireEvent.keyDown(stars[0], { key: "Enter", ctrlKey: true });
    fireEvent.keyUp(stars[0], { key: "Enter", ctrlKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "stars-1", value: { rating: 4 } },
    ]);

    unmount();
    onSubmit.mockClear();
    render(<AnnotationHarness labels={[STAR_LABEL]} onSubmit={onSubmit} />);
    const clickStars = starButtons();
    fireEvent.click(clickStars[3]);
    clickStars[3].focus();
    fireEvent.keyDown(clickStars[3], { key: "Enter", metaKey: true });
    fireEvent.keyUp(clickStars[3], { key: "Enter", metaKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "stars-1", value: { rating: 4 } },
    ]);
  });

  it("thumbs keyboard 2 with Yes focused and mouse click + Ctrl/Cmd+Enter keep the chosen thumb", async () => {
    const onSubmit = vi.fn();
    const { unmount } = render(
      <AnnotationHarness labels={[THUMBS_LABEL]} onSubmit={onSubmit} />,
    );

    const yesBtn = screen.getByText("Yes").closest(".MuiButtonBase-root");
    fireEvent.keyDown(document.body, { key: "Tab" });
    await waitFor(() => expect(document.activeElement).toBe(yesBtn));

    fireEvent.keyDown(yesBtn, { key: "2" });
    fireEvent.keyDown(yesBtn, { key: "Enter", ctrlKey: true });
    fireEvent.keyUp(yesBtn, { key: "Enter", ctrlKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "thumbs-1", value: { value: "down" } },
    ]);

    unmount();
    onSubmit.mockClear();
    render(<AnnotationHarness labels={[THUMBS_LABEL]} onSubmit={onSubmit} />);
    const yesClickBtn = screen.getByText("Yes").closest(".MuiButtonBase-root");
    fireEvent.click(yesClickBtn);
    yesClickBtn.focus();
    fireEvent.keyDown(yesClickBtn, { key: "Enter", metaKey: true });
    fireEvent.keyUp(yesClickBtn, { key: "Enter", metaKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "thumbs-1", value: { value: "up" } },
    ]);
  });

  it("numeric button choices preserve value on Ctrl+Enter while another button is focused", () => {
    const onSubmit = vi.fn();
    render(
      <AnnotationHarness labels={[NUMERIC_BTN_LABEL]} onSubmit={onSubmit} />,
    );

    const btn0 = screen.getByRole("button", { name: "0" });
    const btn2 = screen.getByRole("button", { name: "2" });
    fireEvent.click(btn2);
    btn0.focus();
    fireEvent.keyDown(btn0, { key: "Enter", ctrlKey: true });
    fireEvent.keyUp(btn0, { key: "Enter", ctrlKey: true });

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "num-btn", value: { value: 2 } },
    ]);
  });

  it("standalone LabelInput ignores modified Enter/Space while keeping plain Enter/Space accessible", () => {
    const onCatSingle = vi.fn();
    const onCatMulti = vi.fn();
    const onStar = vi.fn();
    const onThumb = vi.fn();
    const onNumeric = vi.fn();
    render(
      <>
        <LabelInput
          label={CAT_SINGLE}
          value={{ selected: ["Option 2"] }}
          onChange={onCatSingle}
        />
        <LabelInput
          label={CAT_MULTI}
          value={{ selected: ["Tag 2"] }}
          onChange={onCatMulti}
        />
        <LabelInput
          label={STAR_LABEL}
          value={{ rating: 4 }}
          onChange={onStar}
        />
        <LabelInput
          label={THUMBS_LABEL}
          value={{ value: "down" }}
          onChange={onThumb}
        />
        <LabelInput
          label={NUMERIC_BTN_LABEL}
          value={{ value: 2 }}
          onChange={onNumeric}
        />
      </>,
    );

    const opt1 = screen.getByText("Option 1").closest(".MuiButtonBase-root");
    const tag1 = screen.getByText("Tag 1").closest(".MuiButtonBase-root");
    const star1 = starButtons()[0];
    const yesBtn = screen.getByText("Yes").closest(".MuiButtonBase-root");
    const numBtn0 = screen.getByRole("button", { name: "0" });

    // Modified Enter/Space never activates options even without shortcuts hook.
    for (const el of [opt1, tag1, star1, yesBtn, numBtn0]) {
      expect(fireEvent.keyDown(el, { key: "Enter", ctrlKey: true })).toBe(
        false,
      );
      expect(fireEvent.keyUp(el, { key: "Enter", ctrlKey: true })).toBe(false);
      expect(fireEvent.keyDown(el, { key: "Enter", metaKey: true })).toBe(
        false,
      );
      expect(fireEvent.keyDown(el, { key: "Enter", altKey: true })).toBe(false);
      expect(fireEvent.keyDown(el, { key: " ", ctrlKey: true })).toBe(false);
      expect(fireEvent.keyUp(el, { key: " ", ctrlKey: true })).toBe(false);
      expect(fireEvent.keyUp(el, { key: " ", metaKey: true })).toBe(false);
      fireEvent.click(el, { ctrlKey: true, detail: 0 });
    }
    expect(onCatSingle).not.toHaveBeenCalled();
    expect(onCatMulti).not.toHaveBeenCalled();
    expect(onStar).not.toHaveBeenCalled();
    expect(onThumb).not.toHaveBeenCalled();
    expect(onNumeric).not.toHaveBeenCalled();

    // Unmodified Enter, Space, and clicks remain fully accessible.
    fireEvent.keyDown(opt1, { key: "Enter" });
    fireEvent.keyDown(tag1, { key: " " });
    fireEvent.keyUp(tag1, { key: " " });
    fireEvent.keyDown(star1, { key: " " });
    fireEvent.keyUp(star1, { key: " " });
    fireEvent.keyDown(yesBtn, { key: "Enter" });
    fireEvent.click(numBtn0);
    expect(onCatSingle).toHaveBeenCalledWith({ selected: ["Option 1"] });
    expect(onCatMulti).toHaveBeenCalledWith({ selected: ["Tag 2", "Tag 1"] });
    expect(onStar).toHaveBeenCalledWith({ rating: 1 });
    expect(onThumb).toHaveBeenCalledWith({ value: "up" });
    expect(onNumeric).toHaveBeenCalledWith({ value: 0 });
  });

  it("lets editable text controls consume Ctrl/Cmd+Enter while still submitting unhandled textareas once", () => {
    const onSubmit = vi.fn();
    const onCommentSubmit = vi.fn();
    const { unmount } = render(
      <ShortcutTextHarness
        onSubmit={onSubmit}
        onCommentSubmit={onCommentSubmit}
      />,
    );

    const notes = screen.getByLabelText("Plain notes");
    notes.focus();
    fireEvent.keyDown(notes, { key: "Enter", ctrlKey: true });
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onCommentSubmit).not.toHaveBeenCalled();

    const commentBox = screen.getByLabelText("Discussion comment");
    commentBox.focus();
    fireEvent.keyDown(commentBox, { key: "Enter", ctrlKey: true });
    expect(onCommentSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledTimes(1);

    // Direct dispatch on document and Cmd+S from a textarea submit once each;
    // Ctrl+Shift+S and Ctrl+Alt+Enter do not trigger submission.
    fireEvent.keyDown(document, { key: "Enter", ctrlKey: true });
    fireEvent.keyDown(notes, { key: "s", metaKey: true });
    fireEvent.keyDown(notes, { key: "S", ctrlKey: true, shiftKey: true });
    fireEvent.keyDown(notes, { key: "Enter", ctrlKey: true, altKey: true });
    expect(onSubmit).toHaveBeenCalledTimes(3);

    // Text label textarea inside LabelPanel submits cleanly on Ctrl+Enter.
    unmount();
    onSubmit.mockClear();
    render(
      <AnnotationHarness
        labels={[TEXT_LABEL]}
        annotations={[
          { label_id: "text-1", value: { text: "Looks accurate" } },
        ]}
        onSubmit={onSubmit}
      />,
    );
    const textInput = screen.getByPlaceholderText("Write rationale...");
    textInput.focus();
    fireEvent.keyDown(textInput, { key: "Enter", ctrlKey: true });
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0].annotations).toEqual([
      { label_id: "text-1", value: { text: "Looks accurate" } },
    ]);
  });
});
