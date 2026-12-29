import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, waitFor } from "@testing-library/react";
import { KeyboardSensor } from "@dnd-kit/core";
import { render, screen } from "src/utils/test-utils";
import EditImages from "./EditImages";

const URL_A = "https://example.com/image-a.png";
const URL_B = "https://example.com/image-b.png";
const URL_C = "https://example.com/image-c.png";

const dndSpy = vi.hoisted(() => ({
  onDragEnd: null,
  sensors: [],
  sortableItems: [],
  useSortableCalls: [],
  pointerDownSpy: vi.fn(),
  reset() {
    this.onDragEnd = null;
    this.sensors = [];
    this.sortableItems = [];
    this.useSortableCalls = [];
    this.pointerDownSpy.mockReset();
  },
}));

vi.mock("@dnd-kit/core", async (importOriginal) => {
  const actual = await importOriginal();
  const MockDndContext = (props) => {
    dndSpy.onDragEnd = props.onDragEnd;
    dndSpy.sensors = props.sensors || [];
    return <actual.DndContext {...props} />;
  };
  MockDndContext.propTypes = {
    onDragEnd: PropTypes.func,
    sensors: PropTypes.array,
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
      const res = actual.useSortable(args);
      return {
        ...res,
        listeners: {
          ...res.listeners,
          onPointerDown: (...eventArgs) => {
            dndSpy.pointerDownSpy(args.id);
            return res.listeners?.onPointerDown?.(...eventArgs);
          },
        },
      };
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

function getStyleRulesForClasses(el) {
  const emotionClasses = Array.from(el.classList).filter((cls) =>
    /^css-/.test(cls),
  );
  const chunks = [];
  document.querySelectorAll("style").forEach((styleEl) => {
    if (styleEl.textContent) {
      chunks.push(styleEl.textContent);
    }
    try {
      const rules = styleEl.sheet?.cssRules;
      if (rules) {
        for (const rule of Array.from(rules)) {
          chunks.push(rule.cssText);
        }
      }
    } catch {
      // ignore unreadable stylesheets
    }
  });
  const allCss = chunks.join("\n");
  const matchedRules = emotionClasses.flatMap((cls) => {
    const escaped = cls.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const re = new RegExp(`\\.${escaped}[^{]*\\{[^}]*\\}`, "g");
    return allCss.match(re) || [];
  });
  return { emotionClasses, matchedRules, allCss };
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
        const item = img.closest(".sortable-image-item");
        expect(item).not.toBeNull();
        expect(
          item.querySelector('.drag-handle[aria-roledescription="sortable"]'),
        ).not.toBeNull();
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

  it("scopes touchAction, sortable attributes, and drag listeners to the drag handle so the grid stays touch-scrollable", () => {
    render(
      <EditImages
        params={{ value: JSON.stringify([URL_A, URL_B]) }}
        onClose={vi.fn()}
        onCellValueChanged={vi.fn()}
      />,
    );

    const firstImg = screen.getByRole("img", { name: "Image 1" });
    const thumbnail = firstImg.closest(".sortable-image-item");
    const handle = screen.getByRole("button", { name: "Reorder image 1" });

    expect(thumbnail).not.toBeNull();
    expect(thumbnail).not.toHaveAttribute("role");
    expect(thumbnail).not.toHaveAttribute("tabindex");
    expect(thumbnail).not.toHaveAttribute("aria-roledescription");
    expect(handle).toHaveAttribute("aria-roledescription", "sortable");
    expect(handle).toHaveAttribute("tabindex", "0");

    const sortableActivators = document.querySelectorAll(
      '[aria-roledescription="sortable"]',
    );
    expect(sortableActivators).toHaveLength(2);
    sortableActivators.forEach((el) => {
      expect(el).toHaveClass("drag-handle");
    });

    expect(dndSpy.sensors.some((s) => s.sensor === KeyboardSensor)).toBe(true);

    const { emotionClasses, matchedRules, allCss } =
      getStyleRulesForClasses(thumbnail);
    expect(emotionClasses.length).toBeGreaterThan(0);
    expect(matchedRules.length).toBeGreaterThan(0);
    expect(matchedRules.join("\n")).toMatch(/user-select\s*:\s*none/i);
    expect(matchedRules.join("\n")).not.toMatch(/touch-action\s*:\s*none/i);
    expect(thumbnail.style.touchAction).not.toBe("none");
    expect(thumbnail.getAttribute("style") || "").not.toMatch(
      /touch-action\s*:\s*none/i,
    );
    expect(handle.style.touchAction).toBe("none");
    expect(allCss).toMatch(/@media\s*\(\s*hover\s*:\s*none\s*\)/i);

    fireEvent.pointerDown(thumbnail);
    expect(dndSpy.pointerDownSpy).not.toHaveBeenCalled();

    fireEvent.pointerDown(handle);
    expect(dndSpy.pointerDownSpy).toHaveBeenCalledTimes(1);
    expect(dndSpy.pointerDownSpy).toHaveBeenCalledWith(dndSpy.sortableItems[0]);
  });

  it("preserves user-selected file order when FileReader resolves out of order", async () => {
    const OriginalFileReader = global.FileReader;
    const pendingReaders = [];

    class DeferredFileReader {
      readAsDataURL(file) {
        pendingReaders.push({ reader: this, file });
      }
    }

    global.FileReader = DeferredFileReader;
    const onCellValueChanged = vi.fn();

    try {
      const { container } = render(
        <EditImages
          params={{ value: null }}
          onClose={vi.fn()}
          onCellValueChanged={onCellValueChanged}
        />,
      );

      const fileInput = container.querySelector('input[type="file"]');
      const files = [
        new File(["first"], "first.png", { type: "image/png" }),
        new File(["second"], "second.png", { type: "image/png" }),
        new File(["third"], "third.png", { type: "image/png" }),
      ];

      fireEvent.change(fileInput, { target: { files } });
      await waitFor(() => {
        expect(pendingReaders).toHaveLength(3);
      });

      // Resolve out of order: third -> first -> second
      act(() => {
        pendingReaders[2].reader.result = "data:image/png;base64,THIRD";
        pendingReaders[2].reader.onload?.();
        pendingReaders[0].reader.result = "data:image/png;base64,FIRST";
        pendingReaders[0].reader.onload?.();
        pendingReaders[1].reader.result = "data:image/png;base64,SECOND";
        pendingReaders[1].reader.onload?.();
      });

      await waitFor(() => {
        expect(getRenderedImageSrcs()).toEqual([
          "data:image/png;base64,FIRST",
          "data:image/png;base64,SECOND",
          "data:image/png;base64,THIRD",
        ]);
      });

      fireEvent.click(screen.getByRole("button", { name: /save/i }));
      expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
        JSON.stringify([
          "data:image/png;base64,FIRST",
          "data:image/png;base64,SECOND",
          "data:image/png;base64,THIRD",
        ]),
      );
    } finally {
      global.FileReader = OriginalFileReader;
    }
  });

  it("keeps relative order and omits failed reads without null entries", async () => {
    const OriginalFileReader = global.FileReader;
    const pendingReaders = [];

    class DeferredFileReader {
      readAsDataURL(file) {
        pendingReaders.push({ reader: this, file });
      }
    }

    global.FileReader = DeferredFileReader;
    const onCellValueChanged = vi.fn();

    try {
      const { container } = render(
        <EditImages
          params={{ value: null }}
          onClose={vi.fn()}
          onCellValueChanged={onCellValueChanged}
        />,
      );

      const fileInput = container.querySelector('input[type="file"]');
      const files = [
        new File(["first"], "first.png", { type: "image/png" }),
        new File(["broken"], "broken.png", { type: "image/png" }),
        new File(["third"], "third.png", { type: "image/png" }),
      ];

      fireEvent.change(fileInput, { target: { files } });
      await waitFor(() => {
        expect(pendingReaders).toHaveLength(3);
      });

      act(() => {
        pendingReaders[2].reader.result = "data:image/png;base64,THIRD";
        pendingReaders[2].reader.onload?.();
        pendingReaders[1].reader.result = null;
        pendingReaders[1].reader.onerror?.();
        pendingReaders[0].reader.result = "data:image/png;base64,FIRST";
        pendingReaders[0].reader.onload?.();
      });

      await waitFor(() => {
        expect(getRenderedImageSrcs()).toEqual([
          "data:image/png;base64,FIRST",
          "data:image/png;base64,THIRD",
        ]);
      });

      fireEvent.click(screen.getByRole("button", { name: /save/i }));
      expect(onCellValueChanged.mock.calls[0][0].newValue).toBe(
        JSON.stringify([
          "data:image/png;base64,FIRST",
          "data:image/png;base64,THIRD",
        ]),
      );
    } finally {
      global.FileReader = OriginalFileReader;
    }
  });
});
