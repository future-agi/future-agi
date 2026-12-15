import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, waitFor } from "@testing-library/react";
import { render, screen } from "src/utils/test-utils";
import EditImages from "./EditImages";

const URL_A = "https://example.com/image-a.png";
const URL_B = "https://example.com/image-b.png";
const URL_C = "https://example.com/image-c.png";

const dndSpy = vi.hoisted(() => ({
  onDragEnd: null,
  sortableItems: [],
  useSortableCalls: [],
  reset() {
    this.onDragEnd = null;
    this.sortableItems = [];
    this.useSortableCalls = [];
  },
}));

vi.mock("@dnd-kit/core", async (importOriginal) => {
  const actual = await importOriginal();
  const MockDndContext = (props) => {
    dndSpy.onDragEnd = props.onDragEnd;
    return <actual.DndContext {...props} />;
  };
  MockDndContext.propTypes = {
    onDragEnd: PropTypes.func,
  };
  return {
    ...actual,
    DndContext: MockDndContext,
  };
});

vi.mock("@dnd-kit/sortable", async (importOriginal) => {
  const actual = await importOriginal();
  const MockSortableContext = (props) => {
    dndSpy.sortableItems = [...props.items];
    return <actual.SortableContext {...props} />;
  };
  MockSortableContext.propTypes = {
    items: PropTypes.array,
  };
  return {
    ...actual,
    SortableContext: MockSortableContext,
    useSortable: (args) => {
      dndSpy.useSortableCalls.push(args.id);
      return actual.useSortable(args);
    },
  };
});

function getRenderedImageSrcs() {
  return screen
    .getAllByRole("img")
    .filter((img) => /^Image \d+$/.test(img.getAttribute("alt") || ""))
    .map((img) => img.getAttribute("src"));
}

function getDeleteButtons() {
  return Array.from(document.querySelectorAll("button.delete-btn"));
}

describe("EditImages", () => {
  beforeEach(() => {
    dndSpy.reset();
  });

  it("keeps stable sortable IDs on reorder and saves a plain array of URL strings", () => {
    const onClose = vi.fn();
    const onCellValueChanged = vi.fn();

    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B, URL_C]) }}
        onClose={onClose}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    expect(getRenderedImageSrcs()).toEqual([URL_A, URL_B, URL_C]);
    screen
      .getAllByRole("img")
      .filter((img) => /^Image \d+$/.test(img.getAttribute("alt") || ""))
      .forEach((img) => {
        expect(img).toHaveAttribute("draggable", "false");
        expect(img.closest('[aria-roledescription="sortable"]')).not.toBeNull();
      });
    const initialIds = [...dndSpy.sortableItems];
    expect(initialIds).toHaveLength(3);
    expect(new Set(initialIds).size).toBe(3);

    // Drag first image to the end
    act(() => {
      dndSpy.onDragEnd({
        active: { id: initialIds[0] },
        over: { id: initialIds[2] },
      });
    });

    expect(getRenderedImageSrcs()).toEqual([URL_B, URL_C, URL_A]);
    // Moved item must retain its original ID at its new slot instead of re-keying by index
    expect(dndSpy.sortableItems).toEqual([
      initialIds[1],
      initialIds[2],
      initialIds[0],
    ]);

    fireEvent.click(screen.getByRole("button", { name: /save/i }));

    expect(onCellValueChanged).toHaveBeenCalledTimes(1);
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      JSON.stringify([URL_B, URL_C, URL_A]),
    );
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("reorders cells with duplicate image URLs without collapsing or losing items", () => {
    const onCellValueChanged = vi.fn();

    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B, URL_A]) }}
        onClose={vi.fn()}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    const initialIds = [...dndSpy.sortableItems];
    expect(initialIds).toHaveLength(3);
    expect(new Set(initialIds).size).toBe(3);

    // Drag second item (URL_B) to the end
    act(() => {
      dndSpy.onDragEnd({
        active: { id: initialIds[1] },
        over: { id: initialIds[2] },
      });
    });

    expect(getRenderedImageSrcs()).toEqual([URL_A, URL_A, URL_B]);
    expect(dndSpy.sortableItems).toEqual([
      initialIds[0],
      initialIds[2],
      initialIds[1],
    ]);

    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      JSON.stringify([URL_A, URL_A, URL_B]),
    );
  });

  it("ignores drag end when dropped outside a valid target (over is null)", () => {
    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B]) }}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
      />,
    );

    const initialIds = [...dndSpy.sortableItems];

    expect(() => {
      act(() => {
        dndSpy.onDragEnd({
          active: { id: initialIds[0] },
          over: null,
        });
      });
    }).not.toThrow();

    expect(getRenderedImageSrcs()).toEqual([URL_A, URL_B]);
    expect(dndSpy.sortableItems).toEqual(initialIds);
  });

  it("deletes the moved image cleanly after reordering", async () => {
    const onCellValueChanged = vi.fn();

    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B, URL_C]) }}
        onClose={vi.fn()}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    const initialIds = [...dndSpy.sortableItems];

    // Move URL_A (slot 0) to the end (slot 2) -> [URL_B, URL_C, URL_A]
    act(() => {
      dndSpy.onDragEnd({
        active: { id: initialIds[0] },
        over: { id: initialIds[2] },
      });
    });

    expect(getRenderedImageSrcs()).toEqual([URL_B, URL_C, URL_A]);

    // Click delete on the 3rd thumbnail (now URL_A)
    const deleteButtons = getDeleteButtons();
    expect(deleteButtons).toHaveLength(3);
    fireEvent.click(deleteButtons[2]);

    expect(
      screen.getByText(/Are you sure you want to delete Image 3\?/i),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /^Delete$/i }));

    await waitFor(() => {
      expect(getRenderedImageSrcs()).toEqual([URL_B, URL_C]);
    });
    expect(dndSpy.sortableItems).toEqual([initialIds[1], initialIds[2]]);

    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      JSON.stringify([URL_B, URL_C]),
    );
  });

  it("appends newly uploaded images via Add More with unique draggable IDs", async () => {
    const onCellValueChanged = vi.fn();

    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B]) }}
        onClose={vi.fn()}
        onCellValueChanged={onCellValueChanged}
      />,
    );

    const initialIds = [...dndSpy.sortableItems];
    const fileInput = document.querySelector('input[type="file"]');
    const file = new File(["fake-png"], "added.png", { type: "image/png" });

    fireEvent.change(fileInput, { target: { files: [file] } });

    await waitFor(() => {
      expect(getRenderedImageSrcs()).toHaveLength(3);
    });

    const updatedIds = [...dndSpy.sortableItems];
    expect(updatedIds).toHaveLength(3);
    expect(new Set(updatedIds).size).toBe(3);
    expect(updatedIds.slice(0, 2)).toEqual(initialIds);

    const addedUrl = getRenderedImageSrcs()[2];
    expect(addedUrl).toMatch(/^data:image\/png;base64,/);

    // Drag the newly added image to the first position
    act(() => {
      dndSpy.onDragEnd({
        active: { id: updatedIds[2] },
        over: { id: updatedIds[0] },
      });
    });

    expect(getRenderedImageSrcs()).toEqual([addedUrl, URL_A, URL_B]);
    expect(dndSpy.sortableItems).toEqual([
      updatedIds[2],
      updatedIds[0],
      updatedIds[1],
    ]);

    fireEvent.click(screen.getByRole("button", { name: /save/i }));
    expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
      JSON.stringify([addedUrl, URL_A, URL_B]),
    );
  });
});
