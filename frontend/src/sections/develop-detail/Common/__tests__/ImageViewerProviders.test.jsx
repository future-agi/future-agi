import React, { useState } from "react";
import { act, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SingleImageViewerProvider from "../SingleImageViewer/SingleImageViewerProvider";
import { useSingleImageViewContext } from "../SingleImageViewer/SingleImageContext";
import {
  MultiImageViewerProvider,
  useMultiImageViewContext,
} from "../MultiImageViewer";

vi.mock("yet-another-react-lightbox", () => ({
  default: ({ open, index }) => (
    <div data-testid="lightbox" data-open={String(open)} data-index={index} />
  ),
}));

vi.mock("yet-another-react-lightbox/styles.css", () => ({}));

let renders = 0;
let captured = null;
let bumpParent = null;

const SingleConsumer = React.memo(function SingleConsumer() {
  renders += 1;
  captured = useSingleImageViewContext();
  return null;
});

const MultiConsumer = React.memo(function MultiConsumer() {
  renders += 1;
  captured = useMultiImageViewContext();
  return null;
});

function SingleParent() {
  const [tick, setTick] = useState(0);
  bumpParent = () => setTick((t) => t + 1);
  return (
    <div data-testid="parent" data-tick={tick}>
      <SingleImageViewerProvider>
        <SingleConsumer />
      </SingleImageViewerProvider>
    </div>
  );
}

function MultiParent() {
  const [tick, setTick] = useState(0);
  bumpParent = () => setTick((t) => t + 1);
  return (
    <div data-testid="parent" data-tick={tick}>
      <MultiImageViewerProvider>
        <MultiConsumer />
      </MultiImageViewerProvider>
    </div>
  );
}

describe("image viewer providers", () => {
  beforeEach(() => {
    renders = 0;
    captured = null;
    bumpParent = null;
  });

  describe("SingleImageViewerProvider", () => {
    it("does not re-render a memoised consumer when the parent re-renders", () => {
      render(<SingleParent />);
      expect(renders).toBe(1);

      act(() => bumpParent());
      act(() => bumpParent());

      expect(screen.getByTestId("parent")).toHaveAttribute("data-tick", "2");
      expect(renders).toBe(1);
    });

    it("opens and closes the lightbox through setImageUrl", () => {
      render(<SingleParent />);
      expect(screen.getByTestId("lightbox")).toHaveAttribute(
        "data-open",
        "false",
      );

      act(() => captured.setImageUrl("https://x/a.png"));
      expect(screen.getByTestId("lightbox")).toHaveAttribute(
        "data-open",
        "true",
      );
      expect(captured.imageUrl).toBe("https://x/a.png");

      act(() => captured.setImageUrl(null));
      expect(screen.getByTestId("lightbox")).toHaveAttribute(
        "data-open",
        "false",
      );
      expect(captured.imageUrl).toBeNull();
    });
  });

  describe("MultiImageViewerProvider", () => {
    it("does not re-render a memoised consumer when the parent re-renders", () => {
      render(<MultiParent />);
      expect(renders).toBe(1);

      act(() => bumpParent());
      act(() => bumpParent());

      expect(screen.getByTestId("parent")).toHaveAttribute("data-tick", "2");
      expect(renders).toBe(1);
    });

    it("opens the lightbox at the given index and closes it through setImages", () => {
      render(<MultiParent />);
      expect(screen.getByTestId("lightbox")).toHaveAttribute(
        "data-open",
        "false",
      );

      act(() => captured.setImages(["a", "b"], 1));
      const lightbox = screen.getByTestId("lightbox");
      expect(lightbox).toHaveAttribute("data-open", "true");
      expect(lightbox).toHaveAttribute("data-index", "1");
      expect(captured.images).toEqual(["a", "b"]);
      expect(captured.startIndex).toBe(1);

      act(() => captured.setImages([]));
      expect(screen.getByTestId("lightbox")).toHaveAttribute(
        "data-open",
        "false",
      );
      expect(captured.images).toEqual([]);
      expect(captured.startIndex).toBe(0);
    });
  });
});
