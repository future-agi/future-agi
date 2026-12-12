import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render,
  screen,
  userEvent,
  within,
} from "src/utils/test-utils";
import ConversationCard from "../ConversationCard";
import Conversation from "../Conversation";
import ShowTrace from "../../TracesDrawer/ShowTrace";

// A side listed in `content_unavailable` shows only the stored, shortened
// preview. Its card keeps the preview on screen but never copies it.
const { copy, toast, store, conversationProps } = vi.hoisted(() => ({
  copy: vi.fn(),
  toast: vi.fn(),
  store: { viewType: "raw" },
  conversationProps: [],
}));

vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  copyToClipboard: copy,
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));

vi.mock("../../TracesDrawer/useTraceDrawerStore", async (importOriginal) => ({
  ...(await importOriginal()),
  useTraceDrawerStore: () => ({
    viewType: store.viewType,
    setViewType: () => {},
  }),
}));

// Records the props ShowTrace passes and still renders the real Conversation,
// so the Conversation-level cases below assert real rendered cards.
vi.mock("../Conversation", async (importOriginal) => {
  const actual = await importOriginal();
  const RealConversation = actual.default;
  const ConversationSpy = (props) => {
    conversationProps.push(props);
    return <RealConversation {...props} />;
  };
  return { ...actual, default: ConversationSpy };
});

vi.mock("../TraceCardRightSection", () => ({
  default: () => <div data-testid="trace-card-right" />,
}));

const ARIA_LABEL = "Copy unavailable: full content could not be loaded";
const TOOLTIP =
  "Full content unavailable. Copying the shortened preview is disabled.";
const CHIP = "content-unavailable-chip";
const PREVIEW = "Shortened preview of the reply";
const HUMAN_TEXT = "Where is my order";
const AI_TEXT = "It ships today";
const COLUMN = Object.freeze({ headerName: "AI", dataType: "string" });

const renderCard = (props = {}) =>
  render(
    <ConversationCard
      value={{ cellValue: PREVIEW }}
      column={COLUMN}
      {...props}
    />,
  );

// Each card sits in a bordered box; its "Human" / "AI" heading is in a Stack
// directly inside that box. Scope to it: Conversation also renders a scroll
// button in jsdom (every rect is zero).
const cardOf = (heading) =>
  screen.getByText(heading).parentElement.parentElement;
const copyButtonOf = (heading) => within(cardOf(heading)).getByRole("button");

const lastConversationProps = () =>
  conversationProps[conversationProps.length - 1];

beforeEach(() => {
  store.viewType = "raw";
  copy.mockClear();
  toast.mockClear();
  conversationProps.length = 0;
});

describe("ConversationCard copy with full content", () => {
  it.each([
    ["absent", {}],
    ["false", { contentUnavailable: false }],
  ])(
    "copies the text and confirms when contentUnavailable is %s",
    async (_label, props) => {
      const user = userEvent.setup();
      renderCard(props);

      const button = screen.getByRole("button");
      expect(button).not.toBeDisabled();
      expect(screen.queryByRole("button", { name: ARIA_LABEL })).toBeNull();

      await user.click(button);

      expect(copy).toHaveBeenCalledTimes(1);
      expect(copy).toHaveBeenCalledWith(PREVIEW);
      expect(toast).toHaveBeenCalledTimes(1);
      expect(toast).toHaveBeenCalledWith("Copied to clipboard", {
        variant: "success",
      });
    },
  );

  it("copies the text in the markdown tab", async () => {
    store.viewType = "markdown";
    const user = userEvent.setup();
    renderCard();

    await user.click(screen.getByRole("button"));

    expect(copy).toHaveBeenCalledTimes(1);
    expect(copy).toHaveBeenCalledWith(PREVIEW);
    expect(toast).toHaveBeenCalledWith("Copied to clipboard", {
      variant: "success",
    });
  });
});

describe("ConversationCard copy when only the preview is available", () => {
  it("disables copy, never copies or toasts, and still shows the preview", async () => {
    const user = userEvent.setup({ pointerEventsCheck: 0 });
    renderCard({ contentUnavailable: true });

    const button = screen.getByRole("button", { name: ARIA_LABEL });
    expect(button).toBeDisabled();

    fireEvent.click(button);
    fireEvent.click(button.parentElement);
    await user.click(button);
    act(() => button.focus());
    await user.keyboard("{Enter}");
    await user.keyboard(" ");

    expect(copy).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
    // The page-level chip labels the preview; the card adds no marker.
    expect(screen.queryByTestId(CHIP)).toBeNull();
  });

  it("explains on hover why copy is disabled", async () => {
    renderCard({ contentUnavailable: true });

    const button = screen.getByRole("button", { name: ARIA_LABEL });
    expect(screen.queryByRole("tooltip")).toBeNull();

    fireEvent.mouseOver(button.parentElement);

    const tooltip = await screen.findByRole("tooltip");
    expect(within(tooltip).getByText(TOOLTIP)).toBeInTheDocument();
    expect(copy).not.toHaveBeenCalled();
  });

  it("stays disabled in the markdown tab and still shows the preview", () => {
    store.viewType = "markdown";
    renderCard({ contentUnavailable: true });

    const button = screen.getByRole("button", { name: ARIA_LABEL });
    expect(button).toBeDisabled();

    fireEvent.click(button);

    expect(copy).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    expect(screen.getByText(PREVIEW)).toBeInTheDocument();
  });

  it.each([
    ["null", null],
    ["empty", ""],
    ["undefined", undefined],
    ["number", 42],
    ["object", { text: "preview" }],
  ])(
    "disables copy without throwing for a %s cellValue",
    (_label, cellValue) => {
      render(
        <ConversationCard
          value={{ cellValue }}
          column={COLUMN}
          contentUnavailable
        />,
      );

      const button = screen.getByRole("button", { name: ARIA_LABEL });
      expect(button).toBeDisabled();

      fireEvent.click(button);

      expect(copy).not.toHaveBeenCalled();
      expect(toast).not.toHaveBeenCalled();
    },
  );

  it("disables copy without throwing when value is missing", () => {
    render(<ConversationCard column={COLUMN} contentUnavailable />);

    expect(screen.getByRole("button", { name: ARIA_LABEL })).toBeDisabled();
  });

  it("re-enables copy when contentUnavailable turns false", () => {
    const { rerender } = render(
      <ConversationCard
        value={{ cellValue: null }}
        column={COLUMN}
        contentUnavailable
      />,
    );
    expect(screen.getByRole("button", { name: ARIA_LABEL })).toBeDisabled();

    rerender(
      <ConversationCard
        value={{ cellValue: null }}
        column={COLUMN}
        contentUnavailable={false}
      />,
    );

    expect(screen.queryByRole("button", { name: ARIA_LABEL })).toBeNull();
    const button = screen.getByRole("button");
    expect(button).not.toBeDisabled();

    fireEvent.click(button);

    expect(copy).toHaveBeenCalledTimes(1);
    expect(copy).toHaveBeenCalledWith("null");
    expect(toast).toHaveBeenCalledWith("Copied to clipboard", {
      variant: "success",
    });
  });
});

describe("Conversation with unavailable sides", () => {
  const renderConversation = (contentUnavailable) =>
    render(
      <Conversation
        human={HUMAN_TEXT}
        ai={AI_TEXT}
        activeSessionId="session-1"
        contentUnavailable={contentUnavailable}
      />,
    );

  it("scopes each card to its own text", () => {
    renderConversation(undefined);

    expect(within(cardOf("Human")).getByText(HUMAN_TEXT)).toBeInTheDocument();
    expect(within(cardOf("Human")).queryByText(AI_TEXT)).toBeNull();
    expect(within(cardOf("AI")).getByText(AI_TEXT)).toBeInTheDocument();
    expect(within(cardOf("AI")).queryByText(HUMAN_TEXT)).toBeNull();
  });

  it("disables only the Human copy when the input is listed", () => {
    renderConversation(["input"]);

    const human = copyButtonOf("Human");
    const ai = copyButtonOf("AI");
    expect(human).toBeDisabled();
    expect(human).toHaveAccessibleName(ARIA_LABEL);
    expect(ai).not.toBeDisabled();

    fireEvent.click(human);
    expect(copy).not.toHaveBeenCalled();

    fireEvent.click(ai);
    expect(copy).toHaveBeenCalledTimes(1);
    expect(copy).toHaveBeenCalledWith(AI_TEXT);
    expect(toast).toHaveBeenCalledTimes(1);
    // Both previews stay on screen.
    expect(screen.getByText(HUMAN_TEXT)).toBeInTheDocument();
    expect(screen.getByText(AI_TEXT)).toBeInTheDocument();
  });

  it("disables only the AI copy when the output is listed", () => {
    renderConversation(["output"]);

    const human = copyButtonOf("Human");
    const ai = copyButtonOf("AI");
    expect(human).not.toBeDisabled();
    expect(ai).toBeDisabled();
    expect(ai).toHaveAccessibleName(ARIA_LABEL);

    fireEvent.click(ai);
    expect(copy).not.toHaveBeenCalled();

    fireEvent.click(human);
    expect(copy).toHaveBeenCalledTimes(1);
    expect(copy).toHaveBeenCalledWith(HUMAN_TEXT);
  });

  it("disables both copies when both sides are listed", () => {
    renderConversation(["input", "output"]);

    const human = copyButtonOf("Human");
    const ai = copyButtonOf("AI");
    expect(human).toBeDisabled();
    expect(ai).toBeDisabled();

    fireEvent.click(human);
    fireEvent.click(ai);
    expect(copy).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it.each([
    ["an unknown side", ["bogus"]],
    ["null", null],
    ["undefined", undefined],
    ["a string", "input"],
  ])("leaves both copies enabled for %s", (_label, contentUnavailable) => {
    renderConversation(contentUnavailable);

    const human = copyButtonOf("Human");
    const ai = copyButtonOf("AI");
    expect(human).not.toBeDisabled();
    expect(ai).not.toBeDisabled();
    expect(screen.queryByRole("button", { name: ARIA_LABEL })).toBeNull();

    fireEvent.click(human);
    fireEvent.click(ai);
    expect(copy).toHaveBeenCalledTimes(2);
    expect(copy).toHaveBeenNthCalledWith(1, HUMAN_TEXT);
    expect(copy).toHaveBeenNthCalledWith(2, AI_TEXT);
  });
});

describe("ShowTrace passes contentUnavailable to Conversation", () => {
  it("passes the list unchanged and keeps the chip", () => {
    const sides = Object.freeze(["output"]);
    render(
      <ShowTrace
        traceId="trace-1"
        human={HUMAN_TEXT}
        ai={AI_TEXT}
        contentUnavailable={sides}
      />,
    );

    expect(lastConversationProps().contentUnavailable).toBe(sides);
    expect(lastConversationProps().human).toBe(HUMAN_TEXT);
    expect(lastConversationProps().ai).toBe(AI_TEXT);
    expect(screen.getByTestId(CHIP)).toBeInTheDocument();
    expect(
      screen.getByText("Full content unavailable — preview shown"),
    ).toBeInTheDocument();
    expect(copyButtonOf("Human")).not.toBeDisabled();
    expect(copyButtonOf("AI")).toBeDisabled();
  });

  it("passes undefined and renders no chip without the prop", () => {
    render(<ShowTrace traceId="trace-2" human={HUMAN_TEXT} ai={AI_TEXT} />);

    expect(conversationProps.length).toBeGreaterThan(0);
    expect(lastConversationProps().contentUnavailable).toBeUndefined();
    expect(screen.queryByTestId(CHIP)).toBeNull();
    expect(copyButtonOf("Human")).not.toBeDisabled();
    expect(copyButtonOf("AI")).not.toBeDisabled();
  });
});
