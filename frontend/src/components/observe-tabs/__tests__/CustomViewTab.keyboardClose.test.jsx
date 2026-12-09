import { describe, it, expect, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { render, screen } from "src/utils/test-utils";
import CustomViewTab from "../CustomViewTab";
import { rulesOf } from "src/utils/__tests__/styleRules";

// The close (x) of a saved-view tab can be reached and used without a mouse:
// it is in the tab order with a name, Enter and Space close the view (and do
// not also open it), and it shows when the tab or the x has keyboard focus.

const VIEW = { id: "v1", name: "Errors last week" };

const renderTab = (props = {}) => {
  const handlers = {
    onClick: vi.fn(),
    onClose: vi.fn(),
    onContextMenu: vi.fn(),
    onRenameSubmit: vi.fn(),
    onRenameCancel: vi.fn(),
  };
  render(
    <CustomViewTab
      view={VIEW}
      shortcut="4"
      isActive={false}
      {...handlers}
      {...props}
    />,
  );
  return handlers;
};

// Every emotion rule (selector and body) whose selector names this class.
const rulesNaming = (cls) => {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = [];
  const re = /([^{}]+)\{([^{}]*)\}/g;
  let m = re.exec(css);
  while (m) {
    if (m[1].includes(`.${cls}`))
      out.push({ selector: m[1].trim(), body: m[2] });
    m = re.exec(css);
  }
  return out;
};

const cssClassOf = (el) => [...el.classList].find((c) => c.startsWith("css-"));

describe("CustomViewTab close (x) by keyboard", () => {
  it("puts the close of an inactive tab in the tab order with the view's name", async () => {
    const user = userEvent.setup();
    renderTab();
    const close = screen.getByRole("button", {
      name: "Close view Errors last week",
    });
    await user.tab(); // the tab itself
    await user.tab(); // its close
    expect(close).toHaveFocus();
  });

  it("closes the view on Enter without opening it", async () => {
    const user = userEvent.setup();
    const { onClick, onClose } = renderTab();
    await user.tab();
    await user.tab();
    await user.keyboard("{Enter}");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledWith("v1");
    expect(onClick).not.toHaveBeenCalled();
  });

  it("closes the view on Space without opening it", async () => {
    const user = userEvent.setup();
    const { onClick, onClose } = renderTab();
    await user.tab();
    await user.tab();
    await user.keyboard(" ");
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledWith("v1");
    expect(onClick).not.toHaveBeenCalled();
  });

  it("still opens the view on Enter when the tab itself has focus", async () => {
    const user = userEvent.setup();
    const { onClick, onClose } = renderTab();
    await user.tab();
    await user.keyboard("{Enter}");
    expect(onClick).toHaveBeenCalledWith("view-v1");
    expect(onClose).not.toHaveBeenCalled();
  });

  it("keeps the tab's own name and the hover rule for the close", () => {
    renderTab();
    const close = screen.getByRole("button", {
      name: "Close view Errors last week",
    });
    const tab = close.closest("button");
    expect(tab).not.toBeNull();
    // Named by its tooltip, as before; the x does not change it.
    expect(tab).toHaveAccessibleName("Errors last week · Press 4");
    const tabClass = cssClassOf(tab);
    const hover = rulesNaming(tabClass).find((r) =>
      /:hover \.close-btn$/.test(r.selector),
    );
    expect(hover?.body).toMatch(/opacity:1/);
  });

  it("shows the close when the tab or the close has keyboard focus", () => {
    renderTab();
    const close = screen.getByRole("button", {
      name: "Close view Errors last week",
    });
    const tab = close.closest("button");
    const tabRules = rulesNaming(cssClassOf(tab));
    const tabFocus = tabRules.find((r) =>
      /:focus-visible \.close-btn$/.test(r.selector),
    );
    expect(tabFocus?.body).toMatch(/opacity:1/);

    const closeRules = rulesNaming(cssClassOf(close));
    const ownFocus = closeRules.find((r) =>
      new RegExp(`\\.${cssClassOf(close)}:focus-visible$`).test(r.selector),
    );
    expect(ownFocus?.body).toMatch(/opacity:1/);
    // A visible focus ring that takes no room.
    expect(ownFocus?.body).toMatch(/outline:/);
    expect(ownFocus?.body).not.toMatch(/(^|;)(padding|margin|border)[^;]*:/);
  });

  it("shows the active tab's close without focus and hides an inactive one", () => {
    const { unmount } = render(
      <CustomViewTab
        view={VIEW}
        isActive
        onClick={vi.fn()}
        onClose={vi.fn()}
        onContextMenu={vi.fn()}
        onRenameSubmit={vi.fn()}
        onRenameCancel={vi.fn()}
      />,
    );
    const activeClose = document.querySelector(".close-btn");
    expect(rulesOf(activeClose).base.opacity).toBe("1");
    expect(rulesOf(activeClose).base.width).toBe("12px");
    unmount();
    renderTab();
    const inactiveClose = document.querySelector(".close-btn");
    expect(rulesOf(inactiveClose).base.opacity).toBe("0");
    expect(rulesOf(inactiveClose).base.width).toBe("12px");
  });
});
