// @vitest-environment jsdom
// E724-4: Deleting a saved view preserves keyboard focus on the next item,
// previous item, or menu trigger instead of dropping focus to document.body,
// and Undo restores the deleted view cleanly.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

const h = vi.hoisted(() => ({
  views: [],
  deleted: new Map(),
  toastCalls: [],
  remove: vi.fn(),
  restore: vi.fn(),
  create: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: (message, opts) => {
    h.toastCalls.push({ message, opts });
    return { undone: Promise.resolve(false) };
  },
}));
vi.mock("src/api/develop/r3", async (importOriginal) => {
  const actual = await importOriginal();
  const { useQuery, useMutation, useQueryClient } = await import(
    "@tanstack/react-query"
  );
  return {
    ...actual,
    useSavedViews: (surface, scopeId) => {
      const qc = useQueryClient();
      const key = ["test-saved-views", surface, scopeId ?? null];
      const list = useQuery({
        queryKey: key,
        queryFn: async () => [...h.views],
      });
      const remove = useMutation({
        mutationFn: async (id) => {
          h.remove(id);
          const idx = h.views.findIndex((v) => v.id === id);
          if (idx >= 0) {
            const [removed] = h.views.splice(idx, 1);
            h.deleted.set(id, { view: removed, idx });
          }
          return { id };
        },
        onSuccess: () => qc.invalidateQueries({ queryKey: key }),
      });
      const restore = useMutation({
        mutationFn: async (id) => {
          h.restore(id);
          const rec = h.deleted.get(id);
          if (rec) {
            h.views.splice(rec.idx, 0, rec.view);
            h.deleted.delete(id);
          }
          return rec?.view ?? null;
        },
        onSuccess: () => qc.invalidateQueries({ queryKey: key }),
      });
      const create = useMutation({
        mutationFn: async ({ name, state, shared }) => {
          h.create(name, state, shared);
          const created = {
            id: `v-${h.views.length + 1}`,
            name,
            state,
            shared: Boolean(shared),
            mine: true,
            can_delete: true,
            created_by: "Maya Chen",
          };
          h.views.push(created);
          return created;
        },
        onSuccess: () => qc.invalidateQueries({ queryKey: key }),
      });
      return {
        views: list.data ?? [],
        isLoading: list.isLoading,
        loadError: list.error,
        notStored: false,
        reload: list.refetch,
        create: (name, state, opts = {}) =>
          create.mutateAsync({ name, state, shared: opts.shared }),
        remove: (id) => remove.mutateAsync(id),
        restore: (id) => restore.mutateAsync(id),
        isSaving: create.isPending,
      };
    },
  };
});

import SavedViewsMenu, { nextFocusIdAfterDelete } from "../SavedViewsMenu";

const mkView = (id, name) => ({
  id,
  name,
  state: { q: name.toLowerCase() },
  shared: false,
  mine: true,
  can_delete: true,
  created_by: "Maya Chen",
});

let client;
const renderMenu = () =>
  render(
    <QueryClientProvider client={client}>
      <SavedViewsMenu
        surface="datasetList"
        state={{}}
        onApply={vi.fn()}
        isModified={false}
      />
    </QueryClientProvider>,
  );

beforeEach(() => {
  h.views = [
    mkView("v-1", "Alpha"),
    mkView("v-2", "Beta"),
    mkView("v-3", "Gamma"),
  ];
  h.deleted.clear();
  h.toastCalls.length = 0;
  h.remove.mockClear();
  h.restore.mockClear();
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
});

describe("E724-4 nextFocusIdAfterDelete", () => {
  it("picks the next item, falls back to previous for last item, and null when empty", () => {
    const list = [mkView("a", "A"), mkView("b", "B"), mkView("c", "C")];
    expect(nextFocusIdAfterDelete(list, "a")).toBe("b");
    expect(nextFocusIdAfterDelete(list, "b")).toBe("c");
    expect(nextFocusIdAfterDelete(list, "c")).toBe("b");
    expect(nextFocusIdAfterDelete([mkView("only", "Only")], "only")).toBeNull();
  });
});

describe("E724-4 SavedViewsMenu keyboard focus preservation on delete", () => {
  it("moves focus to the next view item when deleting a middle item, and Undo restores it", async () => {
    renderMenu();
    const trigger = screen.getByRole("button", { name: /Views/i });
    fireEvent.click(trigger);

    const menu = await screen.findByRole("menu");
    await within(menu).findByText("Beta");

    const delBeta = within(menu).getByRole("button", { name: "Delete Beta" });
    delBeta.focus();
    fireEvent.click(delBeta);

    await waitFor(() => expect(within(menu).queryByText("Beta")).toBeNull());

    const gammaItem = within(menu).getByRole("menuitem", { name: /Gamma/i });
    await waitFor(() => expect(document.activeElement).toBe(gammaItem));
    expect(document.activeElement).not.toBe(document.body);

    // Undo restores Beta
    const toast = h.toastCalls.find((c) => c.opts?.key === "view-deleted");
    expect(toast).toBeDefined();
    await toast.opts.undo.onUndo();
    expect(await within(menu).findByText("Beta")).toBeVisible();
  });

  it("moves focus to the previous view item when deleting the last item", async () => {
    h.views = [mkView("v-1", "Alpha"), mkView("v-3", "Gamma")];
    renderMenu();
    fireEvent.click(screen.getByRole("button", { name: /Views/i }));

    const menu = await screen.findByRole("menu");
    await within(menu).findByText("Gamma");

    const delGamma = within(menu).getByRole("button", { name: "Delete Gamma" });
    delGamma.focus();
    fireEvent.click(delGamma);

    await waitFor(() => expect(within(menu).queryByText("Gamma")).toBeNull());

    const alphaItem = within(menu).getByRole("menuitem", { name: /Alpha/i });
    await waitFor(() => expect(document.activeElement).toBe(alphaItem));
    expect(document.activeElement).not.toBe(document.body);
  });

  it("returns focus to the menu trigger when deleting the only remaining view, and Undo restores it", async () => {
    h.views = [mkView("v-1", "Alpha")];
    renderMenu();
    const trigger = screen.getByRole("button", { name: /Views/i });
    fireEvent.click(trigger);

    const menu = await screen.findByRole("menu");
    await within(menu).findByText("Alpha");

    const delAlpha = within(menu).getByRole("button", { name: "Delete Alpha" });
    delAlpha.focus();
    fireEvent.click(delAlpha);

    await waitFor(() => expect(document.activeElement).toBe(trigger));
    expect(document.activeElement).not.toBe(document.body);

    // Undo restores Alpha so reopening the menu shows it again
    const toast = h.toastCalls.find((c) => c.opts?.key === "view-deleted");
    expect(toast).toBeDefined();
    await toast.opts.undo.onUndo();

    fireEvent.click(trigger);
    const reopened = await screen.findByRole("menu");
    expect(await within(reopened).findByText("Alpha")).toBeVisible();
  });
});
