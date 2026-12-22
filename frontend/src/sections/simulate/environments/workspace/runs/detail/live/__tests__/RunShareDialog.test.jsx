import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import {
  afterAll,
  afterEach,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import { enqueueSnackbar } from "notistack";
import { loadOpenApiContract } from "src/api/contracts/openapi-contract-lazy";
import {
  render,
  screen,
  userEvent,
  waitFor as rtlWaitFor,
} from "src/utils/test-utils";

const waitFor = (cb, opts) => rtlWaitFor(cb, { timeout: 10000, ...opts });
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import { runShareKey } from "src/api/simulate-environments/runShare";
import {
  LIVE_VIEW_FIXTURES,
  LIVE_VIEW_IDS,
} from "src/api/simulate-environments/__mocks__/liveView";
import RunShareDialog, { RunShareButton } from "../RunShareDialog";
import { RUN_SHARE_COPY } from "../runShare.constants";

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const server = setupServer();

function renderWithQuery(ui) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };

  const utils = render(<Wrapper>{ui}</Wrapper>);
  return {
    ...utils,
    queryClient,
    rerender: (nextUi) => utils.rerender(<Wrapper>{nextUi}</Wrapper>),
  };
}

describe("RunShareDialog & RunShareButton (T18)", () => {
  let activeShare;
  let createPayloads;
  let revokeCount;

  // Preload the OpenAPI contract so the first axios request avoids dynamic-import latency.
  beforeAll(() => loadOpenApiContract());

  beforeAll(() => {
    server.listen({ onUnhandledRequest: "error" });
  });

  beforeEach(() => {
    vi.clearAllMocks();
    activeShare = null;
    createPayloads = [];
    revokeCount = 0;

    server.use(
      http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
        if (!activeShare) {
          return HttpResponse.json(
            { status: false, code: "not_found", detail: "No active share." },
            { status: 404 },
          );
        }
        return HttpResponse.json(activeShare);
      }),
      http.post(
        "*/simulate/v3/test-executions/:testExecutionId/share/",
        async ({ request }) => {
          const body = await request.json();
          createPayloads.push(body);
          const seq = createPayloads.length;
          activeShare = {
            ...LIVE_VIEW_FIXTURES.shareResponse,
            token: seq === 1 ? LIVE_VIEW_IDS.shareToken : `shr_rotated_${seq}`,
            url:
              seq === 1
                ? LIVE_VIEW_FIXTURES.shareResponse.url
                : `https://app.futureagi.com/shared/runs/shr_rotated_${seq}`,
            expires_at:
              body.expires_in_days === null
                ? null
                : LIVE_VIEW_FIXTURES.shareResponse.expires_at,
          };
          return HttpResponse.json(activeShare, { status: 201 });
        },
      ),
      http.delete(
        "*/simulate/v3/test-executions/:testExecutionId/share/",
        () => {
          revokeCount += 1;
          activeShare = null;
          return new HttpResponse(null, { status: 204 });
        },
      ),
    );
  });

  afterEach(() => {
    server.resetHandlers();
  });

  afterAll(() => {
    server.close();
  });

  it("hides RunShareButton while the run is still active and disables it when hideWhileActive is false", () => {
    const { rerender } = renderWithQuery(
      <RunShareButton
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.RUNNING}
      />,
    );
    expect(
      screen.queryByRole("button", { name: RUN_SHARE_COPY.button.label }),
    ).not.toBeInTheDocument();

    rerender(
      <RunShareButton
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.QUEUED}
        hideWhileActive={false}
      />,
    );
    expect(
      screen.getByRole("button", { name: RUN_SHARE_COPY.button.label }),
    ).toBeDisabled();

    rerender(
      <RunShareButton
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );
    expect(
      screen.getByRole("button", { name: RUN_SHARE_COPY.button.label }),
    ).toBeEnabled();
  });

  it("blocks share creation and link requests if dialog is opened while a run is active", () => {
    let fetched = false;
    server.use(
      http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () => {
        fetched = true;
        return HttpResponse.json(LIVE_VIEW_FIXTURES.shareResponse);
      }),
    );

    renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.RUNNING}
        runLabel="Run 3 · Customer Support Line"
      />,
    );

    expect(fetched).toBe(false);
    expect(
      screen.getAllByText(RUN_SHARE_COPY.dialog.activeRunNotice).length,
    ).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled();
    expect(
      screen.queryByRole("button", {
        name: RUN_SHARE_COPY.dialog.createButton,
      }),
    ).not.toBeInTheDocument();
  });

  it("creates, copies, replaces, and revokes a read-only run share link on a finished run", async () => {
    const onShareChanged = vi.fn();

    renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.STOPPED}
        runLabel="Run 3 · Customer Support Line"
        onShareChanged={onShareChanged}
      />,
    );

    // Initially empty (404 from GET .../share/)
    await waitFor(() =>
      expect(
        screen.getByText(RUN_SHARE_COPY.dialog.emptyLinkLabel),
      ).toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled();

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.createButton }),
    );

    await waitFor(() =>
      expect(
        screen.getByText(LIVE_VIEW_FIXTURES.shareResponse.url),
      ).toBeInTheDocument(),
    );
    expect(createPayloads).toEqual([{ expires_in_days: 30 }]);
    expect(onShareChanged).toHaveBeenLastCalledWith(
      expect.objectContaining({ token: LIVE_VIEW_IDS.shareToken }),
    );
    expect(
      screen.getByText(RUN_SHARE_COPY.dialog.activeStatusLabel),
    ).toBeInTheDocument();

    // Copy link through reused ShareDialog clipboard controller
    const writeText = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockResolvedValue(undefined);
    await user.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith(
        LIVE_VIEW_FIXTURES.shareResponse.url,
      );
      expect(
        screen.getByRole("button", { name: "Copied" }),
      ).toBeInTheDocument();
    });

    // Replace link rotates token
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.rotateButton }),
    );
    await waitFor(() =>
      expect(
        screen.getByText("https://app.futureagi.com/shared/runs/shr_rotated_2"),
      ).toBeInTheDocument(),
    );

    // Revoke link clears state back to empty
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.revokeButton }),
    );
    await waitFor(() =>
      expect(
        screen.getByText(RUN_SHARE_COPY.dialog.emptyLinkLabel),
      ).toBeInTheDocument(),
    );
    expect(revokeCount).toBe(1);
    expect(onShareChanged).toHaveBeenLastCalledWith(null);
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled();
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      RUN_SHARE_COPY.dialog.revokedToast,
      expect.objectContaining({ variant: "info" }),
    );
  });

  it("shows fixed safe copy on 409 conflict without leaking raw backend messages", async () => {
    server.use(
      http.post("*/simulate/v3/test-executions/:testExecutionId/share/", () =>
        HttpResponse.json(
          {
            status: false,
            code: "conflict",
            detail: "INTERNAL STACK TRACE <script>alert(1)</script>",
          },
          { status: 409 },
        ),
      ),
    );

    renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );

    await waitFor(() =>
      expect(
        screen.getByRole("button", {
          name: RUN_SHARE_COPY.dialog.createButton,
        }),
      ).toBeEnabled(),
    );

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.createButton }),
    );

    await waitFor(() =>
      expect(
        screen.getByText(RUN_SHARE_COPY.dialog.activeRunNotice),
      ).toBeInTheDocument(),
    );
    expect(screen.queryByText(/INTERNAL STACK TRACE/i)).not.toBeInTheDocument();
  });

  it("allows viewers to copy an existing share link but hides create and revoke actions", async () => {
    activeShare = LIVE_VIEW_FIXTURES.shareResponse;

    renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
        canManage={false}
      />,
    );

    await waitFor(() =>
      expect(
        screen.getByText(LIVE_VIEW_FIXTURES.shareResponse.url),
      ).toBeInTheDocument(),
    );
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled();
    expect(
      screen.getByText(RUN_SHARE_COPY.dialog.viewerHint),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: RUN_SHARE_COPY.dialog.revokeButton,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: RUN_SHARE_COPY.dialog.rotateButton,
      }),
    ).not.toBeInTheDocument();
  });

  it("keeps the replacement link displayed and copied if an older in-flight GET resolves after Replace link succeeds", async () => {
    const oldShare = {
      token: "shr_old_token_1",
      url: "https://app.futureagi.com/shared/runs/shr_old_token_1",
      expires_at: "2027-01-03T10:18:00.000Z",
      created_at: "2026-12-04T10:18:00.000Z",
    };
    const newShare = {
      token: "shr_new_token_2",
      url: "https://app.futureagi.com/shared/runs/shr_new_token_2",
      expires_at: "2027-01-03T10:25:00.000Z",
      created_at: "2026-12-04T10:25:00.000Z",
    };

    let getCount = 0;
    let releaseStaleGet = null;
    const staleGetStarted = new Promise((resolve) => {
      server.use(
        http.get(
          "*/simulate/v3/test-executions/:testExecutionId/share/",
          () => {
            getCount += 1;
            if (getCount === 1) {
              return HttpResponse.json(oldShare);
            }
            resolve();
            return new Promise((resolveResponse) => {
              releaseStaleGet = () =>
                resolveResponse(HttpResponse.json(oldShare));
            });
          },
        ),
        http.post("*/simulate/v3/test-executions/:testExecutionId/share/", () =>
          HttpResponse.json(newShare, { status: 201 }),
        ),
      );
    });

    const { queryClient } = renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText(oldShare.url)).toBeInTheDocument(),
    );

    // Start a background GET that captures the old link and stays pending.
    const refetchPromise = queryClient.refetchQueries({
      queryKey: runShareKey(LIVE_VIEW_IDS.testExecutionId),
    });
    await staleGetStarted;

    // Click Replace link while the older GET is still in flight.
    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.rotateButton }),
    );

    await waitFor(() =>
      expect(screen.getByText(newShare.url)).toBeInTheDocument(),
    );

    // Now resolve the stale GET with the revoked old link.
    releaseStaleGet();
    await refetchPromise;

    // The replacement link must remain displayed and Open report / Copy must use it.
    expect(screen.getByText(newShare.url)).toBeInTheDocument();
    expect(screen.queryByText(oldShare.url)).not.toBeInTheDocument();
    expect(
      screen.getByRole("link", {
        name: RUN_SHARE_COPY.dialog.openReportButton,
      }),
    ).toHaveAttribute("href", newShare.url);

    const writeText = vi
      .spyOn(navigator.clipboard, "writeText")
      .mockResolvedValue(undefined);
    await user.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(newShare.url));
  });

  it("keeps the revoked empty state if an older in-flight GET resolves after Revoke link succeeds", async () => {
    const oldShare = {
      token: "shr_revoke_race_1",
      url: "https://app.futureagi.com/shared/runs/shr_revoke_race_1",
      expires_at: "2027-01-03T10:18:00.000Z",
      created_at: "2026-12-04T10:18:00.000Z",
    };

    let getCount = 0;
    let releaseStaleGet = null;
    const staleGetStarted = new Promise((resolve) => {
      server.use(
        http.get(
          "*/simulate/v3/test-executions/:testExecutionId/share/",
          () => {
            getCount += 1;
            if (getCount === 1) {
              return HttpResponse.json(oldShare);
            }
            resolve();
            return new Promise((resolveResponse) => {
              releaseStaleGet = () =>
                resolveResponse(HttpResponse.json(oldShare));
            });
          },
        ),
        http.delete(
          "*/simulate/v3/test-executions/:testExecutionId/share/",
          () => new HttpResponse(null, { status: 204 }),
        ),
      );
    });

    const { queryClient } = renderWithQuery(
      <RunShareDialog
        open
        onClose={vi.fn()}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.STOPPED}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText(oldShare.url)).toBeInTheDocument(),
    );

    const refetchPromise = queryClient.refetchQueries({
      queryKey: runShareKey(LIVE_VIEW_IDS.testExecutionId),
    });
    await staleGetStarted;

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.revokeButton }),
    );

    await waitFor(() =>
      expect(
        screen.getByText(RUN_SHARE_COPY.dialog.emptyLinkLabel),
      ).toBeInTheDocument(),
    );

    releaseStaleGet();
    await refetchPromise;

    expect(
      screen.getByText(RUN_SHARE_COPY.dialog.emptyLinkLabel),
    ).toBeInTheDocument();
    expect(screen.queryByText(oldShare.url)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled();
  });

  it("keeps Revoke, Replace, and Copy disabled across close/reopen while an earlier Replace POST is still pending", async () => {
    const oldShare = {
      token: "shr_before_close_1",
      url: "https://app.futureagi.com/shared/runs/shr_before_close_1",
      expires_at: "2027-01-03T10:18:00.000Z",
      created_at: "2026-12-04T10:18:00.000Z",
    };
    const newShare = {
      token: "shr_after_reopen_2",
      url: "https://app.futureagi.com/shared/runs/shr_after_reopen_2",
      expires_at: "2027-01-03T10:30:00.000Z",
      created_at: "2026-12-04T10:30:00.000Z",
    };

    let releasePost = null;
    let deleteCalls = 0;
    const postStarted = new Promise((resolve) => {
      server.use(
        http.get("*/simulate/v3/test-executions/:testExecutionId/share/", () =>
          HttpResponse.json(oldShare),
        ),
        http.post(
          "*/simulate/v3/test-executions/:testExecutionId/share/",
          () => {
            resolve();
            return new Promise((resolvePost) => {
              releasePost = () =>
                resolvePost(HttpResponse.json(newShare, { status: 201 }));
            });
          },
        ),
        http.delete(
          "*/simulate/v3/test-executions/:testExecutionId/share/",
          () => {
            deleteCalls += 1;
            return new HttpResponse(null, { status: 204 });
          },
        ),
      );
    });

    const onClose = vi.fn();
    const { rerender } = renderWithQuery(
      <RunShareDialog
        open
        onClose={onClose}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText(oldShare.url)).toBeInTheDocument(),
    );

    const user = userEvent.setup();
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.rotateButton }),
    );
    await postStarted;

    // Close and immediately reopen while the Replace POST is still in flight.
    rerender(
      <RunShareDialog
        open={false}
        onClose={onClose}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );
    rerender(
      <RunShareDialog
        open
        onClose={onClose}
        executionId={LIVE_VIEW_IDS.testExecutionId}
        runStatus={LIVE_RUN_STATUS.COMPLETED}
      />,
    );

    // Controls remain locked so an overlapping Revoke DELETE cannot overtake the delayed POST.
    expect(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.revokeButton }),
    ).toBeDisabled();
    expect(
      screen.getByRole("button", {
        name: RUN_SHARE_COPY.dialog.rotatingButton,
      }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Copy" })).toBeDisabled();
    expect(
      screen.getByText(RUN_SHARE_COPY.dialog.creatingLabel),
    ).toBeInTheDocument();
    expect(deleteCalls).toBe(0);

    // Once the delayed POST settles, the reopened dialog shows the new link and unlocks Revoke.
    releasePost();
    await waitFor(() =>
      expect(screen.getByText(newShare.url)).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.revokeButton }),
    ).toBeEnabled();

    // Revoking after settlement cleanly removes the replacement link.
    await user.click(
      screen.getByRole("button", { name: RUN_SHARE_COPY.dialog.revokeButton }),
    );
    await waitFor(() =>
      expect(
        screen.getByText(RUN_SHARE_COPY.dialog.emptyLinkLabel),
      ).toBeInTheDocument(),
    );
    expect(deleteCalls).toBe(1);
  });
});
