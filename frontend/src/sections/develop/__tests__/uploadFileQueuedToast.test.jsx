import {
  MutationObserver,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { render } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import { palette } from "src/theme/palette";

import UploadFileModal from "src/sections/develop/AddDatasetDrawer/UploadFileModal";

// A local-file upload is processed in the background, so the toast must not
// claim the dataset is ready while the job is still queued.

const QUEUED_MESSAGE =
  "Import started. Waiting for all values to be saved.";
const SUCCESS_MESSAGE = 'Created "dataset" · 0 rows';
const UPLOAD_URL = endpoints.develop.uploadDatasetLocalFile;

const mockPost = vi.fn();
const mockEnqueueSnackbar = vi.fn();
const mockMutationOptions = [];

vi.mock("@tanstack/react-query", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useMutation: (options, client) => {
      mockMutationOptions.push(options);
      return actual.useMutation(options, client);
    },
  };
});

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  const pending = () => new Promise(() => {});
  return {
    ...actual,
    default: {
      ...actual.default,
      get: pending,
      put: pending,
      delete: pending,
      post: (...args) => mockPost(...args),
    },
  };
});

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
    useSnackbar: () => ({
      enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
      closeSnackbar: () => {},
    }),
  };
});

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: () => {},
}));

const theme = createTheme({ palette: palette("light") });

async function runSuccessfulUpload(result) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/"]}>
          <Routes>
            <Route
              path="/"
              element={
                <UploadFileModal
                  open={false}
                  onClose={() => {}}
                  refreshGrid={() => {}}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );

  // The latest render's options for the mutation that posts the file.
  const options = [...mockMutationOptions].reverse().find((candidate) => {
    mockPost.mockClear();
    mockPost.mockReturnValue(new Promise(() => {}));
    try {
      candidate.mutationFn?.({});
    } catch {
      return false;
    }
    return mockPost.mock.calls[0]?.[0] === UPLOAD_URL;
  });
  expect(options).toBeTruthy();

  mockPost.mockReset();
  mockPost.mockResolvedValue({ data: { status: true, result } });
  mockEnqueueSnackbar.mockClear();
  await new MutationObserver(client, options).mutate(new FormData());
}

describe("local file dataset upload toast", () => {
  beforeEach(() => {
    mockMutationOptions.length = 0;
    mockPost.mockReset();
    mockEnqueueSnackbar.mockClear();
  });

  it("says the upload started while the file is still being processed", async () => {
    await runSuccessfulUpload({
      dataset_id: "d1",
      processing_status: "queued",
    });

    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      QUEUED_MESSAGE,
      expect.objectContaining({ variant: "default" }),
    );
    expect(
      mockEnqueueSnackbar.mock.calls.map(([message]) => message),
    ).not.toContain(SUCCESS_MESSAGE);
  });

  it("keeps the success toast once processing has completed", async () => {
    await runSuccessfulUpload({
      dataset_id: "d1",
      processing_status: "completed",
    });

    expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
      SUCCESS_MESSAGE,
      expect.objectContaining({ variant: "success" }),
    );
    expect(
      mockEnqueueSnackbar.mock.calls.map(([message]) => message),
    ).not.toContain(QUEUED_MESSAGE);
  });
});
