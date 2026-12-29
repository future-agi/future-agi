import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  fireEvent,
  render as baseRender,
  screen,
} from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import MediaReference from "../MediaReference";
import { refetchAfterMs } from "src/api/project/observe-media";

const render = (ui) =>
  baseRender(
    createElement(
      QueryClientProvider,
      {
        client: new QueryClient({
          defaultOptions: { queries: { retry: false } },
        }),
      },
      ui,
    ),
  );

const getMock = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: getMock } };
});
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

const ID = "0b9f3a52-6a1e-4d0c-9d7c-1f2b3c4d5e6f";
const token = (mime) => `@@@fi-media:${ID}:${mime}:9000@@@`;

const signedUrls = (expiresIn) => {
  let n = 0;
  getMock.mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        url: `https://storage.example/signed-${(n += 1)}`,
        expires_in: expiresIn,
      },
    },
  }));
};

beforeEach(() => {
  getMock.mockReset();
  vi.useFakeTimers({ shouldAdvanceTime: true });
});
afterEach(() => {
  vi.useRealTimers();
});

describe("when a signed url is read again", () => {
  it.each([
    [300, 240000],
    [600, 480000],
    [60, 48000],
    [4, 3200],
    [0.5, 1000],
  ])("a url that lives %s s is read again after %s ms", (life, ms) => {
    expect(refetchAfterMs({ expires_in: life })).toBe(ms);
  });

  it("falls back to a minute when the lifetime is unknown", () => {
    expect(refetchAfterMs(undefined)).toBe(60000);
    expect(refetchAfterMs({ expires_in: "x" })).toBe(60000);
  });
});

describe("playing media is not reset by a refetch", () => {
  it.each([
    ["video/mp4", "video", "Video in this message"],
    ["audio/mpeg", "audio", "Audio in this message"],
  ])(
    "a %s element keeps its src across a refetch",
    async (mime, tag, label) => {
      signedUrls(4);
      const { container } = render(
        createElement(MediaReference, { token: token(mime) }),
      );
      await screen.findByLabelText(label);
      const element = container.querySelector(tag);
      expect(element).toHaveAttribute(
        "src",
        "https://storage.example/signed-1",
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3500);
      });
      expect(getMock.mock.calls.length).toBeGreaterThanOrEqual(2);
      expect(container.querySelector(tag)).toBe(element);
      expect(element).toHaveAttribute(
        "src",
        "https://storage.example/signed-1",
      );
    },
  );

  it("takes the newest url when the element reports an error", async () => {
    signedUrls(4);
    const { container } = render(
      createElement(MediaReference, { token: token("video/mp4") }),
    );
    await screen.findByLabelText("Video in this message");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3500);
    });
    const video = container.querySelector("video");
    fireEvent.error(video);
    expect(video.getAttribute("src")).not.toBe(
      "https://storage.example/signed-1",
    );
    expect(video.getAttribute("src")).toMatch(/signed-\d+$/);
  });
});

describe("an image still refreshes before its url expires", () => {
  it("reads a new url at 80% of a 300 s life and shows it", async () => {
    signedUrls(300);
    render(createElement(MediaReference, { token: token("image/png") }));
    const first = await screen.findByRole("img", {
      name: "Image in this message",
    });
    expect(first).toHaveAttribute("src", "https://storage.example/signed-1");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(100 * 1000);
    });
    // Not yet: the old cap would already have read again at 60 s.
    expect(getMock.mock.calls.length).toBe(1);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(145 * 1000);
    });
    expect(getMock.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(
      await screen.findByRole("img", { name: "Image in this message" }),
    ).not.toHaveAttribute("src", "https://storage.example/signed-1");
  });
});

describe("a media reference that changes its token", () => {
  const ID_B = "7c1d2e3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f";
  const tokenB = `@@@fi-media:${ID_B}:audio/mpeg:9000@@@`;

  it("plays the new media, not the one it was showing", async () => {
    getMock.mockImplementation(async (url) => ({
      data: {
        status: true,
        result: {
          url: `https://storage.example/${url.includes(ID_B) ? "b" : "a"}`,
          expires_in: 300,
        },
      },
    }));
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const ui = (value) =>
      createElement(
        QueryClientProvider,
        { client },
        createElement(MediaReference, { token: value }),
      );
    const { container, rerender } = baseRender(ui(token("audio/mpeg")));
    await screen.findByLabelText("Audio in this message");
    expect(container.querySelector("audio")).toHaveAttribute(
      "src",
      "https://storage.example/a",
    );
    rerender(ui(tokenB));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(50);
    });
    await screen.findByLabelText("Audio in this message");
    expect(container.querySelector("audio")).toHaveAttribute(
      "src",
      "https://storage.example/b",
    );
  });
});
