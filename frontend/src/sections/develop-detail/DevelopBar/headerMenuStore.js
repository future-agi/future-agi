import { useEffect, useRef } from "react";
import { create } from "src/utils/zustand";

/**
 * The dataset header's `⋯` actions (Compare datasets, Optimize, Dataset
 * settings, Duplicate, Copy dataset id, Delete, ...) handed to the Data
 * tab's toolbar, so the page has one overflow menu there: the toolbar's
 * `More ▾`. While a toolbar hosts them (`hosts` > 0) the header shows no
 * `⋯` of its own; on the other tabs nothing hosts them and the header keeps
 * its `⋯`.
 *
 * `items` are the header's menu rows as data; each row's `run` calls the
 * header's current handler, so a row never runs a stale closure.
 */
export const useHeaderMenuStore = create(() => ({ hosts: 0, items: [] }));

const signature = (items) =>
  items
    .map((i) =>
      i.divider
        ? "|"
        : [i.id, i.label, i.secondary, i.disabled, i.reason, i.danger].join(
            ":",
          ),
    )
    .join(",");

/** The header publishes its menu rows (called on every header render). */
export function usePublishHeaderMenu(items) {
  const latest = useRef(items);
  latest.current = items;
  const sig = signature(items);
  useEffect(() => {
    useHeaderMenuStore.setState({
      items: latest.current.map((item) =>
        item.divider
          ? { divider: true }
          : {
              ...item,
              run: (e) =>
                latest.current.find((i) => i.id === item.id)?.run?.(e),
            },
      ),
    });
  }, [sig]);
  useEffect(() => () => useHeaderMenuStore.setState({ items: [] }), []);
}

/** True while a toolbar carries the header's menu (the header hides `⋯`). */
export const useHeaderMenuHosted = () => useHeaderMenuStore((s) => s.hosts > 0);

/** A toolbar takes the header's menu rows for its own `More ▾`. */
export function useHostHeaderMenu() {
  useEffect(() => {
    useHeaderMenuStore.setState((s) => ({ hosts: s.hosts + 1 }));
    return () => useHeaderMenuStore.setState((s) => ({ hosts: s.hosts - 1 }));
  }, []);
  return useHeaderMenuStore((s) => s.items);
}
