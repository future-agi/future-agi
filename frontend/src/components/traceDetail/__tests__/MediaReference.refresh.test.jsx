import { createElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, render as baseRender, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import MediaReference from "../MediaReference";

// The media hook reads through react-query.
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
const videoToken = `@@@fi-media:${ID}:video/mp4:9000@@@`;
const imageToken = `@@@fi-media:${ID}:image/png:5120@@@`;

beforeEach(() => {
  getMock.mockReset();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("MediaReference video", () => {
  it("plays a video reference in a video element, not an image", async () => {
    getMock.mockResolvedValue({
      data: {
        status: true,
        result: { url: "https://storage.example/v", expires_in: 300 },
      },
    });
    const { container } = render(
      createElement(MediaReference, { token: videoToken }),
    );
    await screen.findByLabelText("Video in this message");
    const video = container.querySelector("video");
    expect(video).toHaveAttribute("src", "https://storage.example/v");
    expect(video).toHaveAttribute("controls");
    expect(container.querySelector("img")).toBeNull();
  });
});

describe("MediaReference refresh", () => {
  it("asks for a new signed url before the current one expires", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let n = 0;
    getMock.mockImplementation(async () => ({
      data: {
        status: true,
        result: {
          url: `https://storage.example/signed-${(n += 1)}`,
          expires_in: 4,
        },
      },
    }));
    render(createElement(MediaReference, { token: imageToken }));
    const first = await screen.findByRole("img", {
      name: "Image in this message",
    });
    expect(first).toHaveAttribute("src", "https://storage.example/signed-1");
    // The URL lives 4 s: a second read must come before 4 s are over.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3500);
    });
    expect(getMock.mock.calls.length).toBeGreaterThanOrEqual(2);
    expect(
      await screen.findByRole("img", { name: "Image in this message" }),
    ).not.toHaveAttribute("src", "https://storage.example/signed-1");
  });
});
