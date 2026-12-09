import { describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import TraceTreeV2 from "../TraceTreeV2";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const ROOT = "e2e-native-copilot-known-1-a-long-shared-run-prefix-and-its-end";
const CHILD = "chat-child-span-with-a-long-name";
const span = (id, name, children = []) => ({
  observation_span: { id, name, observation_type: "chain", status: "OK" },
  children,
});
const spans = [span("root", ROOT, [span("child", CHILD)])];

const renderTree = (keepRootInView) =>
  render(
    <TraceTreeV2
      spans={spans}
      onSelectSpan={vi.fn()}
      keepRootInView={keepRootInView}
    />,
  );

const nameStyle = (name) => window.getComputedStyle(screen.getByText(name));

describe("TraceTreeV2 root span name", () => {
  it("wraps the desktop root name and leaves child names on a single line", () => {
    renderTree(true);
    expect(nameStyle(ROOT).whiteSpace).not.toBe("nowrap");
    expect(nameStyle(ROOT).overflowWrap).toBe("anywhere");
    expect(screen.getByText(ROOT)).toHaveAttribute("title", ROOT);
    expect(nameStyle(CHILD).whiteSpace).toBe("nowrap");
  });

  it("keeps the root on one line when the drawer opts out", () => {
    renderTree(false);
    expect(nameStyle(ROOT).whiteSpace).toBe("nowrap");
    expect(screen.getByText(ROOT)).not.toHaveAttribute("title");
  });
});
