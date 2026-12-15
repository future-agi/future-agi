import { describe, it, expect, vi } from "vitest";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import CustomJsonViewer from "../CustomJsonViewer";

// Mock useDebounce to return value immediately for test determinism
vi.mock("src/hooks/use-debounce", () => ({
  useDebounce: (value) => value,
}));

const sampleObject = {
  model: "gpt-4",
  temperature: 0.7,
  metadata: {
    source: "api",
    tags: ["prod", "v2"],
  },
};

// CustomJsonViewer replaces key-derived test ids with index-based ids
// (json-viewer-entry-<index>) so object keys never appear in DOM attributes.
const getEntryByKey = (key) => screen.queryByText(`"${key}"`);

describe("CustomJsonViewer", () => {
  describe("rendering", () => {
    it("renders json content without search field by default", () => {
      render(<CustomJsonViewer object={sampleObject} />);
      expect(screen.queryByPlaceholderText("Search")).not.toBeInTheDocument();
      expect(getEntryByKey("model")).toBeInTheDocument();
      expect(screen.getByTestId("json-viewer-entry-0")).toBeInTheDocument();
    });

    it("does not copy object keys into DOM attributes", () => {
      const urlKey = "https://example.invalid/private/path?token=abc123";
      const { container } = render(
        <CustomJsonViewer object={{ [urlKey]: "ok", nested: { [urlKey]: 1 } }} />,
      );

      expect(screen.getAllByText(`"${urlKey}"`).length).toBeGreaterThan(0);
      const elements = container.querySelectorAll("*");
      elements.forEach((el) => {
        for (const attr of Array.from(el.attributes)) {
          expect(attr.value).not.toContain("example.invalid");
          expect(attr.value).not.toContain("abc123");
          if (attr.name === "data-testid") {
            expect(attr.value).toMatch(/^json-viewer-entry-\d+$/);
          }
        }
      });
    });

    it("renders search field when searchable is true", () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
    });

    it("uses custom search placeholder", () => {
      render(
        <CustomJsonViewer
          object={sampleObject}
          searchable
          searchPlaceholder="Search attributes..."
        />,
      );
      expect(
        screen.getByPlaceholderText("Search attributes..."),
      ).toBeInTheDocument();
    });

    it("renders empty object when object is null", () => {
      const { container } = render(<CustomJsonViewer object={null} />);
      expect(container).toBeTruthy();
    });
  });

  describe("search filtering", () => {
    it("shows all data when search is empty", () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      expect(getEntryByKey("model")).toBeInTheDocument();
      expect(getEntryByKey("temperature")).toBeInTheDocument();
      expect(getEntryByKey("metadata")).toBeInTheDocument();
    });

    it("filters by key name", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, { target: { value: "model" } });

      await waitFor(() => {
        expect(getEntryByKey("model")).toBeInTheDocument();
        expect(getEntryByKey("temperature")).not.toBeInTheDocument();
      });
    });

    it("filters by nested key name", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, { target: { value: "source" } });

      await waitFor(() => {
        // "metadata" parent should remain since it contains the match
        expect(getEntryByKey("metadata")).toBeInTheDocument();
        expect(getEntryByKey("source")).toBeInTheDocument();
        expect(getEntryByKey("model")).not.toBeInTheDocument();
      });
    });

    it("filters by value", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, { target: { value: "gpt-4" } });

      await waitFor(() => {
        expect(getEntryByKey("model")).toBeInTheDocument();
        expect(getEntryByKey("temperature")).not.toBeInTheDocument();
      });
    });

    it("shows empty result when no match found", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, {
        target: { value: "nonexistentkeyxyz" },
      });

      await waitFor(() => {
        expect(getEntryByKey("model")).not.toBeInTheDocument();
        expect(getEntryByKey("temperature")).not.toBeInTheDocument();
        expect(getEntryByKey("metadata")).not.toBeInTheDocument();
      });
    });

    it("search is case insensitive", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, { target: { value: "MODEL" } });

      await waitFor(() => {
        expect(getEntryByKey("model")).toBeInTheDocument();
      });
    });

    it("restores all data when search is cleared", async () => {
      render(<CustomJsonViewer object={sampleObject} searchable />);
      const searchInput = screen.getByPlaceholderText("Search");

      fireEvent.change(searchInput, { target: { value: "model" } });
      await waitFor(() => {
        expect(getEntryByKey("temperature")).not.toBeInTheDocument();
      });

      fireEvent.change(searchInput, { target: { value: "" } });
      await waitFor(() => {
        expect(getEntryByKey("model")).toBeInTheDocument();
        expect(getEntryByKey("temperature")).toBeInTheDocument();
        expect(getEntryByKey("metadata")).toBeInTheDocument();
      });
    });
  });
});
