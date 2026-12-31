import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import CatalogueCard from "../CatalogueCard";

const BASE_ENTRY = {
  entry_key: "hub:upstream/sample-env",
  name: "Sample Env",
  tagline: "Deterministic benchmark environment.",
  source_kind: "open_environments",
  source_label: "Open environments",
  source_host: "GitHub",
  source_url: "https://github.com/example/sample-env",
  agent_type: "chat",
  agent_type_label: "Chat",
  support_status: "checks_pending",
  support_label: "Checks pending",
  can_run: false,
  can_prepare: false,
  byo_only: false,
  tasks_count: 25,
  splits: ["test"],
  rl_access: "eval_only",
  rl_access_label: "Eval only",
  interest_count: 0,
  user_requested: false,
};

describe("CatalogueCard", () => {
  it("renders a single-target card for primary_action=use and opens on start", () => {
    const onOpen = vi.fn();
    const entry = {
      ...BASE_ENTRY,
      entry_key: "release:retail",
      name: "Retail Desk",
      can_run: true,
      primary_action: "use",
      support_status: "ready_to_run",
      support_label: "Ready to run",
    };

    render(
      <CatalogueCard
        entry={entry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    const buttons = screen.getAllByRole("button");
    expect(buttons).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Open Retail Desk" }));
    expect(onOpen).toHaveBeenCalledWith(entry, "start");
  });

  it("renders Import button for primary_action=import_benchmark and Continue import when paused", () => {
    const onOpen = vi.fn();
    const specEntry = {
      ...BASE_ENTRY,
      entry_key: "public_benchmark:tau-bench-retail",
      benchmark_id: "tau-bench-retail",
      name: "τ-bench Retail",
      source_kind: "public_benchmark",
      source_label: "Public benchmark",
      primary_action: "import_benchmark",
    };

    const { rerender } = render(
      <CatalogueCard
        entry={specEntry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    const importBtn = screen.getByRole("button", { name: "Import" });
    fireEvent.click(importBtn);
    expect(onOpen).toHaveBeenCalledWith(specEntry, "import");

    const pausedEntry = {
      ...specEntry,
      acquisition: {
        kind: "benchmark_import",
        id: "imp-42",
        state: "parity_passed",
        stale: false,
      },
    };
    rerender(
      <CatalogueCard
        entry={pausedEntry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    const continueBtn = screen.getByRole("button", { name: "Continue import" });
    fireEvent.click(continueBtn);
    expect(onOpen).toHaveBeenLastCalledWith(pausedEntry, "import");
  });

  it("renders Import button for primary_action=prepare", () => {
    const onOpen = vi.fn();
    const entry = {
      ...BASE_ENTRY,
      primary_action: "prepare",
      can_prepare: true,
    };

    render(
      <CatalogueCard
        entry={entry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Import" }));
    expect(onOpen).toHaveBeenCalledWith(entry, "world");
  });

  it("renders Add to my environments button for primary_action=add", () => {
    const onOpen = vi.fn();
    const entry = {
      ...BASE_ENTRY,
      primary_action: "add",
      can_fork: true,
    };

    render(
      <CatalogueCard
        entry={entry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Add to my environments" }),
    );
    expect(onOpen).toHaveBeenCalledWith(entry, "world");
  });

  it("renders Import with ALK button for primary_action=byo_cli", () => {
    const onOpen = vi.fn();
    const entry = {
      ...BASE_ENTRY,
      primary_action: "byo_cli",
      byo_only: true,
    };

    render(
      <CatalogueCard
        entry={entry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Import with ALK" }));
    expect(onOpen).toHaveBeenCalledWith(entry, "world");
  });

  it("renders View on source and demand button for primary_action=request", () => {
    const onRequestInterest = vi.fn();
    const entry = {
      ...BASE_ENTRY,
      primary_action: "request",
    };

    render(
      <CatalogueCard
        entry={entry}
        onOpen={vi.fn()}
        onRequestInterest={onRequestInterest}
      />,
    );

    expect(
      screen.getByRole("link", { name: /View on source/ }),
    ).toHaveAttribute("href", entry.source_url);
    fireEvent.click(
      screen.getByRole("button", { name: "Tell us you need this" }),
    );
    expect(onRequestInterest).toHaveBeenCalledWith(entry.entry_key);
  });

  it("shows live Importing… or Certifying… chip with spinner while acquisition runs and keeps card clickable", () => {
    const onOpen = vi.fn();
    const preparingEntry = {
      ...BASE_ENTRY,
      primary_action: "prepare",
      can_prepare: true,
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-1",
        state: "materializing",
        stale: false,
      },
    };

    const { rerender } = render(
      <CatalogueCard
        entry={preparingEntry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    const status = screen.getByTestId("card-acquisition-status");
    expect(status).toHaveTextContent("Importing…");
    expect(within(status).getByRole("progressbar")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Import" })).toBeNull();

    // Clicking the card still opens the drawer.
    fireEvent.click(screen.getByRole("button", { name: "Open Sample Env" }));
    expect(onOpen).toHaveBeenCalledWith(preparingEntry, "start");

    const certifyingEntry = {
      ...preparingEntry,
      acquisition: {
        ...preparingEntry.acquisition,
        state: "certifying",
      },
    };
    rerender(
      <CatalogueCard
        entry={certifyingEntry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );
    expect(screen.getByTestId("card-acquisition-status")).toHaveTextContent(
      "Certifying…",
    );

    const importingEntry = {
      ...BASE_ENTRY,
      entry_key: "public_benchmark:tau-bench",
      primary_action: "import_benchmark",
      acquisition: {
        kind: "benchmark_import",
        id: "imp-7",
        state: "checking_parity",
        stale: false,
      },
    };
    rerender(
      <CatalogueCard
        entry={importingEntry}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    expect(screen.getByTestId("card-acquisition-status")).toHaveTextContent(
      "Importing…",
    );
    expect(screen.queryByRole("button", { name: "Import" })).toBeNull();
  });

  it("shows Import failed · Retry or Taking longer · Retry when acquisition failed or is stale", () => {
    const onOpen = vi.fn();
    const failedPrepare = {
      ...BASE_ENTRY,
      primary_action: "prepare",
      acquisition: {
        kind: "upstream_prepare",
        id: "pin-2",
        state: "failed",
        error_message: "Sandbox error",
        stale: false,
      },
    };

    const { rerender } = render(
      <CatalogueCard
        entry={failedPrepare}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Import failed · Retry" }),
    );
    expect(onOpen).toHaveBeenCalledWith(failedPrepare, "world");

    const staleImport = {
      ...BASE_ENTRY,
      entry_key: "public_benchmark:gsm8k",
      primary_action: "import_benchmark",
      acquisition: {
        kind: "benchmark_import",
        id: "imp-9",
        state: "locking",
        stale: true,
      },
    };
    rerender(
      <CatalogueCard
        entry={staleImport}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    fireEvent.click(
      screen.getByRole("button", { name: "Taking longer · Retry" }),
    );
    expect(onOpen).toHaveBeenLastCalledWith(staleImport, "import");
  });

  it("falls back cleanly when primary_action and acquisition are absent", () => {
    const onOpen = vi.fn();
    render(
      <CatalogueCard
        entry={{ ...BASE_ENTRY, can_prepare: true }}
        onOpen={onOpen}
        onRequestInterest={vi.fn()}
      />,
    );

    expect(screen.getByRole("button", { name: "Import" })).toBeInTheDocument();
  });
});
