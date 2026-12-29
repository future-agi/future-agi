import { createRef } from "react";
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import CursorGridPagination from "../CursorGridPagination";

const NEXT = '[aria-label="Next page"]';
const ASSISTANT = '[aria-label="Ask the AI assistant"]';

let frames;
let observers;

beforeEach(() => {
  frames = new Map();
  observers = new Set();
  let id = 0;
  vi.stubGlobal("requestAnimationFrame", (run) => {
    frames.set(++id, run);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (frame) => frames.delete(frame));
  vi.stubGlobal(
    "ResizeObserver",
    class {
      targets = new Set();

      constructor(run) {
        this.run = run;
        observers.add(this);
      }

      observe(target) {
        this.targets.add(target);
      }

      unobserve(target) {
        this.targets.delete(target);
      }

      disconnect() {
        observers.delete(this);
      }
    },
  );
  vi.stubGlobal("innerWidth", 768);
  vi.stubGlobal("innerHeight", 1400);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function flushFrame() {
  const pending = [...frames.values()];
  frames.clear();
  act(() => pending.forEach((run) => run()));
}

function resize(target) {
  observers.forEach((observer) => {
    if (observer.targets.has(target)) observer.run([{ target }]);
  });
}

// Icon readiness is unrelated to the pager's layout triggers in jsdom.
vi.mock("src/components/iconify", () => ({ default: () => null }));

function mockPagerRects(getOffset) {
  return vi
    .spyOn(HTMLElement.prototype, "getBoundingClientRect")
    .mockImplementation(function () {
      if (this.matches(ASSISTANT)) return new DOMRect(716, 1344, 40, 40);
      const offset = getOffset();
      if (this.matches(NEXT)) {
        const inset =
          parseFloat(this.parentElement.style.paddingInlineEnd) || 0;
        return new DOMRect(670 - inset, 1301 + offset, 63, 32);
      }
      if (this.querySelector(`:scope > ${NEXT}`))
        return new DOMRect(454, 1301 + offset, 282, 32);
      if (this.querySelector(`:scope > .MuiStack-root > ${NEXT}`))
        return new DOMRect(16, 1292 + offset, 736, 49);
      return new DOMRect();
    });
}

async function renderPager() {
  let offset = 0;
  const readRect = mockPagerRects(() => offset);

  render(
    <>
      <button aria-label="Ask the AI assistant" />
      <main>
        <div role="status">Host update in progress.</div>
        <section>
          <div>
            <CursorGridPagination
              hasMore
              page={1}
              pageSize={25}
              onPageChange={vi.fn()}
              onPageSizeChange={vi.fn()}
            />
          </div>
        </section>
      </main>
    </>,
  );

  await act(async () => {});
  flushFrame();

  return {
    notice: screen.getByRole("status"),
    controls: screen.getByRole("button", { name: "Next page" }).parentElement,
    readRect,
    movePager: () => (offset = 44),
  };
}

describe("assistant clearance after content moves the pager", () => {
  it("clears Next after text above the pager grows without resizing it", async () => {
    const { notice, controls, movePager } = await renderPager();
    expect(controls.style.paddingInlineEnd).toBe("");

    const message = notice.firstChild;
    await act(async () => {
      movePager();
      message.data = "The host is applying the current update. Please wait.";
      message.data += " See the update status for more details.";
    });

    flushFrame();
    expect(parseFloat(controls.style.paddingInlineEnd)).toBeGreaterThan(17);
  });

  it("clears Next when an earlier ancestor sibling resizes silently", async () => {
    const { controls, movePager } = await renderPager();
    const notice = document.createElement("div");
    await act(async () => {
      // A late notice enters the layout before it needs its own resize watch.
      screen.getByRole("main").prepend(notice);
    });
    flushFrame();
    expect(controls.style.paddingInlineEnd).toBe("");

    movePager();
    resize(notice);
    flushFrame();
    expect(parseFloat(controls.style.paddingInlineEnd)).toBeGreaterThan(17);
  });

  it("clears Next when a late sibling's margin moves the pager", async () => {
    const { controls, movePager, readRect } = await renderPager();
    const main = screen.getByRole("main");
    const lateNotice = document.createElement("div");
    const unrelated = document.createElement("div");
    await act(async () => {
      main.prepend(lateNotice);
      main.append(unrelated);
    });
    flushFrame();
    expect(controls.style.paddingInlineEnd).toBe("");

    await act(async () => {
      movePager();
      lateNotice.style.marginBottom = "44px";
    });
    expect(frames.size).toBe(1);
    flushFrame();
    expect(parseFloat(controls.style.paddingInlineEnd)).toBeGreaterThan(17);

    readRect.mockClear();
    await act(async () => {
      controls.parentElement.style.color = "blue";
      controls.style.color = "blue";
      unrelated.style.color = "blue";
    });
    expect(frames.size).toBe(0);
    flushFrame();
    expect(readRect).not.toHaveBeenCalled();
  });

  it("ignores text edits after the pager but still measures edits before it", async () => {
    const { notice, readRect } = await renderPager();
    const later = document.createElement("div");
    const text = document.createTextNode("Later content");
    later.append(text);
    await act(async () => {
      screen.getByRole("main").append(later);
    });
    flushFrame();
    readRect.mockClear();

    for (let edit = 0; edit < 32; edit += 1) {
      await act(async () => {
        text.data = `Update ${edit}`;
      });
      flushFrame();
    }
    expect(readRect.mock.calls).toHaveLength(0);

    await act(async () => {
      later.append(document.createElement("span"));
    });
    expect(frames.size).toBe(0);

    await act(async () => {
      notice.firstChild.data = "Update before the pager";
    });
    expect(frames.size).toBe(1);
    flushFrame();
    expect(readRect).toHaveBeenCalled();
  });

  it("updates clearance when the launcher mounts or unmounts after the pager", async () => {
    const { controls, movePager } = await renderPager();
    const launcher = document.createElement("button");
    launcher.setAttribute("aria-label", "Ask the AI assistant");
    const later = document.createElement("div");
    await act(async () => {
      screen.getByRole("main").append(later);
      document.querySelector(ASSISTANT).hidden = true;
    });
    flushFrame();
    movePager();

    await act(async () => {
      later.append(launcher);
    });
    flushFrame();
    expect(parseFloat(controls.style.paddingInlineEnd)).toBeGreaterThan(17);

    await act(async () => {
      launcher.remove();
    });
    flushFrame();
    expect(controls.style.paddingInlineEnd).toBe("");
  });

  it("ignores text and child updates inside hidden content before the pager", async () => {
    const { notice, readRect } = await renderPager();
    const hidden = document.createElement("div");
    hidden.hidden = true;
    const ariaHidden = document.createElement("div");
    ariaHidden.setAttribute("aria-hidden", "true");
    const child = document.createElement("span");
    child.textContent = "Hidden content";
    hidden.append(child);
    await act(async () => {
      notice.before(hidden, ariaHidden);
    });
    flushFrame();
    readRect.mockClear();

    await act(async () => {
      child.firstChild.data = "Hidden update";
      ariaHidden.append(document.createElement("span"));
    });
    flushFrame();
    expect(readRect).not.toHaveBeenCalled();
    expect(frames.size).toBe(0);
  });

  it("rescans the sibling chain only when an earlier element changes", async () => {
    const { controls } = await renderPager();
    const main = screen.getByRole("main");
    const rescan = vi.spyOn(
      controls.parentElement,
      "previousElementSibling",
      "get",
    );
    const comment = document.createComment("Placeholder");

    await act(async () => {
      main.prepend(comment);
    });
    flushFrame();
    await act(async () => {
      comment.remove();
    });
    flushFrame();
    expect(rescan.mock.calls).toHaveLength(0);

    const later = document.createElement("div");
    await act(async () => {
      main.append(later);
    });
    flushFrame();
    await act(async () => {
      later.remove();
    });
    flushFrame();
    expect(rescan.mock.calls).toHaveLength(0);

    const earlier = document.createElement("div");
    await act(async () => {
      main.prepend(earlier);
    });
    flushFrame();
    expect(rescan).toHaveBeenCalledTimes(1);

    await act(async () => {
      earlier.remove();
    });
    flushFrame();
    expect(rescan).toHaveBeenCalledTimes(2);
  });

  it("refreshes earlier sibling watches when React moves the keyed pager", async () => {
    const noticeRef = createRef();
    mockPagerRects(
      () => parseFloat(noticeRef.current?.style.marginBottom) || 0,
    );
    const notice = <div key="notice" ref={noticeRef} />;
    const pager = (
      <CursorGridPagination
        key="pager"
        hasMore
        page={1}
        pageSize={25}
        onPageChange={vi.fn()}
        onPageSizeChange={vi.fn()}
      />
    );
    const view = (reordered) => (
      <>
        <button aria-label="Ask the AI assistant" />
        <main>{reordered ? [notice, pager] : [pager, notice]}</main>
      </>
    );
    const { rerender } = render(view(false));
    const main = screen.getByRole("main");
    const noticeElement = noticeRef.current;
    const controls = screen.getByRole("button", {
      name: "Next page",
    }).parentElement;
    const pagerElement = controls.parentElement;
    await act(async () => {});
    flushFrame();
    expect(pagerElement.nextElementSibling).toBe(noticeElement);

    const records = [];
    const observer = new MutationObserver((batch) => records.push(...batch));
    observer.observe(main, { childList: true });
    try {
      await act(async () => {
        rerender(view(true));
      });
    } finally {
      observer.disconnect();
    }
    // Only the pager moved; the existing notice is now an earlier sibling.
    expect(records.flatMap(({ addedNodes }) => [...addedNodes])).toEqual([
      pagerElement,
    ]);
    expect(records.flatMap(({ removedNodes }) => [...removedNodes])).toEqual([
      pagerElement,
    ]);
    expect(pagerElement.previousElementSibling).toBe(noticeElement);
    flushFrame();
    expect(controls.style.paddingInlineEnd).toBe("");

    await act(async () => {
      noticeElement.style.marginBottom = "44px";
    });
    expect(frames.size).toBe(1);
    flushFrame();
    expect(parseFloat(controls.style.paddingInlineEnd)).toBeGreaterThan(17);
  });

  it("batches text updates and ignores unrelated style mutations", async () => {
    const { notice, controls, readRect } = await renderPager();
    const message = notice.firstChild;
    await act(async () => {
      message.data = "Applying update.";
      message.data = "Update complete.";
    });
    expect(frames.size).toBe(1);
    const observer = new MutationObserver(() => {});
    observer.observe(controls, {
      attributes: true,
      attributeFilter: ["style"],
    });
    try {
      flushFrame();
      expect(observer.takeRecords()).toHaveLength(0);
    } finally {
      observer.disconnect();
    }

    readRect.mockClear();
    await act(async () => {
      document.body.style.color = "blue";
      document.body.style.removeProperty("color");
    });
    flushFrame();
    expect(readRect).not.toHaveBeenCalled();
    expect(frames.size).toBe(0);
  });
});
