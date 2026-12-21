// Mock handles for the board tests. Kept import-free so a vi.mock factory can
// load it without pulling in the module it is mocking.
import { vi } from "vitest";

export const http = {
  get: vi.fn(),
  delete: vi.fn(),
  patch: vi.fn(),
  navigate: vi.fn(),
};
