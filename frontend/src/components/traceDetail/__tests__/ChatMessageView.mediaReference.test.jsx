import { createElement } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render as baseRender, screen } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import ChatMessageView from "../ChatMessageView";
import MediaReference, { parseMediaRef } from "../MediaReference";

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
const imageToken = `@@@fi-media:${ID}:image/png:5120@@@`;
const audioToken = `@@@fi-media:${ID}:audio/wav:9000@@@`;
const signed = "https://storage.example/signed-image";

beforeEach(() => {
  getMock.mockReset();
  getMock.mockResolvedValue({
    data: { status: true, result: { url: signed, expires_in: 300 } },
  });
});

describe("parseMediaRef", () => {
  it("reads id, mime and size from a reference token", () => {
    expect(parseMediaRef(imageToken)).toEqual({
      id: ID,
      mimeType: "image/png",
      sizeBytes: 5120,
    });
  });

  it.each(["", null, "data:image/png;base64,AAAA", "@@@fi-media:nope@@@"])(
    "returns null for %p",
    (value) => {
      expect(parseMediaRef(value)).toBeNull();
    },
  );
});

describe("MediaReference", () => {
  it("renders an image from the signed url", async () => {
    render(createElement(MediaReference, { token: imageToken }));
    const img = await screen.findByRole("img", {
      name: "Image in this message",
    });
    expect(img).toHaveAttribute("src", signed);
    expect(getMock.mock.calls[0][0]).toContain(ID);
  });

  it("renders audio from the signed url", async () => {
    const { container } = render(
      createElement(MediaReference, { token: audioToken }),
    );
    await screen.findByLabelText("Audio in this message");
    expect(container.querySelector("audio")).toHaveAttribute("src", signed);
  });

  it("says so when the media cannot be loaded", async () => {
    getMock.mockRejectedValue({ status: 404 });
    render(createElement(MediaReference, { token: imageToken }));
    expect(await screen.findByText("Media unavailable")).toBeInTheDocument();
  });
});

describe("ChatMessageView media references", () => {
  it("resolves an offloaded image part to a signed image", async () => {
    const { container } = render(
      createElement(ChatMessageView, {
        input: {
          model: "gpt-4o-mini",
          messages: [
            {
              role: "user",
              content: [{ type: "image_url", image_url: { url: imageToken } }],
            },
          ],
        },
      }),
    );
    const img = await screen.findByRole("img", {
      name: "Image in this message",
    });
    expect(img).toHaveAttribute("src", signed);
    expect(container.textContent).not.toContain("fi-media");
  });
});
