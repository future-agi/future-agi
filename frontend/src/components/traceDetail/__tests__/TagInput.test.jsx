import { describe, expect, it, vi } from "vitest";
import { fireEvent } from "@testing-library/react";
import { render, screen, userEvent } from "src/utils/test-utils";
import TagInput from "../TagInput";
import { hashColor } from "../tagUtils";

vi.mock("src/components/iconify", () => ({
  default: ({ icon, ...props }) => (
    <span data-testid="iconify" data-icon={icon} {...props} />
  ),
}));

const PROJECT_TAGS = [
  { name: "Production", color: hashColor("Production") },
  { name: "Project Beta", color: hashColor("Project Beta") },
  { name: "billing", color: hashColor("billing") },
  { name: "Staging", color: hashColor("Staging") },
];

const renderInput = (props = {}) =>
  render(
    <TagInput
      onAdd={vi.fn()}
      suggestions={PROJECT_TAGS}
      existingNames={[]}
      {...props}
    />,
  );

describe("TagInput existing-tag suggestions", () => {
  it("shows existing tags containing the typed text, without tags already applied", async () => {
    const user = userEvent.setup();
    const onQueryChange = vi.fn();
    renderInput({ existingNames: ["Project Beta"], onQueryChange });

    await user.type(screen.getByPlaceholderText("Add tag..."), "PRO");

    expect(
      screen.getByRole("option", { name: "Production" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("option", { name: "Project Beta" })).toBeNull();
    expect(screen.queryByRole("option", { name: "Staging" })).toBeNull();
    expect(onQueryChange).toHaveBeenLastCalledWith("PRO");
  });

  it("adds a suggestion picked with the mouse and clears the input", async () => {
    const user = userEvent.setup();
    const onAdd = vi.fn();
    renderInput({ onAdd });

    const input = screen.getByPlaceholderText("Add tag...");
    await user.type(input, "prod");
    await user.click(screen.getByRole("option", { name: "Production" }));

    expect(onAdd).toHaveBeenCalledTimes(1);
    expect(onAdd).toHaveBeenCalledWith({
      name: "Production",
      color: hashColor("Production"),
    });
    expect(input).toHaveValue("");
    expect(screen.queryByRole("listbox")).toBeNull();
  });

  it("adds the suggestion highlighted with the arrow keys on Enter, not the typed text", async () => {
    const user = userEvent.setup();
    const onAdd = vi.fn();
    renderInput({ onAdd });

    const input = screen.getByPlaceholderText("Add tag...");
    await user.type(input, "pro");
    await user.keyboard("{ArrowDown}{ArrowDown}");

    const highlighted = screen.getByRole("option", { name: "Project Beta" });
    expect(highlighted).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveAttribute("aria-activedescendant", highlighted.id);

    await user.keyboard("{Enter}");

    expect(onAdd).toHaveBeenCalledTimes(1);
    expect(onAdd).toHaveBeenCalledWith({
      name: "Project Beta",
      color: hashColor("Project Beta"),
    });
    expect(input).toHaveValue("");
  });

  it("wraps ArrowUp to the last suggestion", async () => {
    const user = userEvent.setup();
    const onAdd = vi.fn();
    renderInput({ onAdd });

    await user.type(screen.getByPlaceholderText("Add tag..."), "pro");
    await user.keyboard("{ArrowUp}{Enter}");

    expect(onAdd).toHaveBeenCalledWith({
      name: "Project Beta",
      color: hashColor("Project Beta"),
    });
  });

  it("adds the typed text on Enter when no suggestion is highlighted", async () => {
    const user = userEvent.setup();
    const onAdd = vi.fn();
    renderInput({ onAdd });

    await user.type(screen.getByPlaceholderText("Add tag..."), "pro");
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    await user.keyboard("{Enter}");

    expect(onAdd).toHaveBeenCalledTimes(1);
    expect(onAdd).toHaveBeenCalledWith({
      name: "pro",
      color: hashColor("pro"),
    });
  });
});


describe("TagInput listbox dismissal and focus lifecycle", () => {
  it("dismisses an open suggestion listbox on first Escape and cancels on second Escape", () => {
    const onCancel = vi.fn();
    const parentKeyDown = vi.fn();
    render(
      <div onKeyDown={parentKeyDown}>
        <TagInput
          onAdd={vi.fn()}
          onCancel={onCancel}
          suggestions={["production", "prompt"]}
        />
      </div>,
    );
    const input = screen.getByRole("combobox");
    fireEvent.change(input, { target: { value: "pro" } });
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    fireEvent.keyDown(input, { key: "Escape" });
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(onCancel).not.toHaveBeenCalled();
    expect(parentKeyDown).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(parentKeyDown).toHaveBeenCalledTimes(1);
  });

  it("closes the suggestion listbox when the input blurs with non-empty text and reopens on focus", () => {
    render(
      <TagInput
        onAdd={vi.fn()}
        suggestions={["production", "prompt"]}
      />,
    );
    const input = screen.getByRole("combobox");
    fireEvent.change(input, { target: { value: "pro" } });
    expect(screen.getByRole("listbox")).toBeInTheDocument();

    fireEvent.blur(input);
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();

    fireEvent.focus(input);
    expect(screen.getByRole("listbox")).toBeInTheDocument();
  });
});
