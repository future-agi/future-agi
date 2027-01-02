import React from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  datasetVersionsKey,
  useAsOfVersion,
} from "src/api/develop/dataset-versions";
import VersionHistoryPanel from "../VersionHistoryPanel";
import AsOfBanner from "../AsOfBanner";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      versions: {
        list: (id) => `/datasets/${id}/versions/`,
        changes: (id, version) =>
          `/datasets/${id}/versions/${version}/changes/`,
      },
    },
  },
}));
vi.mock("src/api/develop/row-view", () => ({
  rowViewKeys: { all: (id) => [id] },
}));
vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: vi.fn(),
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ saveVersion: true }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "user-a" }, role: "ADMIN" }),
}));
vi.mock("src/sections/common/ux/CopyButton", () => ({ copyText: vi.fn() }));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/sections/common/ux/viewState", () => ({
  useViewUrlState: () => [{ hq: "", hchips: [] }, vi.fn()],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: vi.fn(),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
vi.mock("../../../states", () => ({
  useRunExperimentStore: { getState: vi.fn() },
}));
vi.mock("../PendingChangesGate", () => ({
  usePendingChangesGate: () => vi.fn(),
}));
vi.mock("../TagVersionDialog", () => ({ default: () => null }));
vi.mock("../VersionChangesDialog", () => ({ default: () => null }));
vi.mock("../VersionHistoryEntry", () => ({
  default: ({ version }) => <div>{`Version ${version.number}`}</div>,
}));
vi.mock("../RestoreVersionDialog", () => ({
  useRestoreDialog: (selector) => selector({ open: vi.fn() }),
}));
vi.mock("../ExperimentLinks", () => ({ default: () => null }));

const theme = createTheme();
const latest = { id: "v6", number: 6, is_latest: true };
const response = (versions) => ({
  data: { result: { versions, limit: 100, offset: 0, has_more: false } },
});
let client;
function Wrapper({ children }) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <BrowserRouter>
          <Routes>
            <Route path="/datasets/:dataset" element={children} />
          </Routes>
        </BrowserRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
}
Wrapper.propTypes = { children: PropTypes.node };
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  window.history.replaceState({}, "", "/datasets/ds-a?history=1&version=4");
  get.mockReset();
});
afterEach(() => {
  cleanup();
  client.clear();
  window.history.replaceState({}, "", "/");
});
const settled = (status) =>
  waitFor(() =>
    expect(client.getQueryState(datasetVersionsKey("ds-a"))?.status).toBe(
      status,
    ),
  );

it("exposes the history error and a retry without losing the requested version", async () => {
  const error = new Error("Version history unavailable");
  get.mockRejectedValue(error);
  const { result } = renderHook(() => useAsOfVersion("ds-a"), {
    wrapper: Wrapper,
  });
  await settled("error");
  await waitFor(() => expect(result.current.isLoading).toBe(false));
  expect.soft(result.current.error).toBe(error);
  expect.soft(result.current.refetch).toEqual(expect.any(Function));
  expect.soft(result.current.asOfNumber).toBe(4);
  expect(result.current.version).toBeNull();
});

it("does not relabel an unknown requested version as latest", async () => {
  get.mockResolvedValue(response([latest]));
  const { result } = renderHook(() => useAsOfVersion("ds-a"), {
    wrapper: Wrapper,
  });
  await waitFor(() => expect(result.current.isLoading).toBe(false));
  expect.soft(result.current.asOfNumber).toBe(4);
  expect(result.current.version).toBeNull();
});

it("keeps an unknown historical URL until the user chooses another view", async () => {
  get.mockResolvedValue(response([latest]));
  render(<AsOfBanner />, { wrapper: Wrapper });
  await settled("success");
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  expect(new URLSearchParams(window.location.search).get("version")).toBe("4");
  expect(new URLSearchParams(window.location.search).get("history")).toBe("1");
});

it("keeps the requested version when a refresh reveals a newer latest", async () => {
  window.history.replaceState({}, "", "/datasets/ds-a?version=5");
  const previous = { id: "v5", number: 5, is_latest: true };
  client.setQueryData(datasetVersionsKey("ds-a"), response([previous]), {
    updatedAt: 1,
  });
  let finishRefresh;
  get
    .mockReturnValueOnce(
      new Promise((resolve) => {
        finishRefresh = resolve;
      }),
    )
    .mockResolvedValue({ data: { result: { counts: {} } } });

  render(<AsOfBanner />, { wrapper: Wrapper });
  await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  expect(new URLSearchParams(window.location.search).get("version")).toBe("5");
  finishRefresh(response([latest, { ...previous, is_latest: false }]));
  const banner = await screen.findByRole("region", { name: "Viewing v5" });
  expect(banner).toBeVisible();
  expect(new URLSearchParams(window.location.search).get("version")).toBe("5");
});

it("shows a failed history read with retry rather than an invented latest version", async () => {
  get.mockRejectedValue(new Error("Version history unavailable"));
  render(<VersionHistoryPanel open grid={<div>Data grid</div>} />, {
    wrapper: Wrapper,
  });
  await settled("error");
  expect.soft(document.body.textContent).not.toContain("vundefined");
  const retry = await screen.findByRole("button", { name: /retry|try again/i });
  const callsBeforeRetry = get.mock.calls.length;
  get.mockResolvedValue(response([latest]));
  fireEvent.click(retry);
  await screen.findByText("1 version · v6 is latest");
  expect(get).toHaveBeenCalledTimes(callsBeforeRetry + 1);
});

it("shows an honest empty history without claiming an undefined latest version", async () => {
  get.mockResolvedValue(response([]));
  render(<VersionHistoryPanel open grid={<div>Data grid</div>} />, {
    wrapper: Wrapper,
  });
  await settled("success");
  await waitFor(() =>
    expect(document.body.textContent).not.toContain("vundefined"),
  );
  expect(screen.getByText(/no (saved )?versions( yet)?/i)).toBeVisible();
});
