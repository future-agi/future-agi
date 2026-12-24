// The same cases on an install without an AG Grid licence, where the app draws
// the select-all checkbox itself. The mode is set before any module loads.
import { vi } from "vitest";
import "./rerunSelectAll.test.jsx";

vi.hoisted(() => {
  globalThis.__FUTURE_AGI_AG_GRID_MODE__ = "community";
});
