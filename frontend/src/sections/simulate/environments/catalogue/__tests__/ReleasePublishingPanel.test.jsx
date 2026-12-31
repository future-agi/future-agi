import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fireEvent,
  render as baseRender,
  screen,
  waitFor,
} from "src/utils/test-utils";

import ReleasePublishingPanel from "../ReleasePublishingPanel";

const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());
const enqueueSnackbar = vi.hoisted(() => vi.fn());

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: (...args) => axiosPost(...args),
  },
}));

const VERSIONS = "/simulate/api/harness-releases/publishing/versions/";
const INSTALLS = "/simulate/api/harness-releases/publishing/installs/";

const version = (number, published) => ({
  release_id: `r${number}`,
  name: "support-desk",
  version: number,
  visibility: published ? "org" : "private",
  published,
});

function render(ui) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return baseRender(
    <QueryClientProvider client={client}>{ui}</QueryClientProvider>,
  );
}

function serve({ versions, installs = [] }) {
  axiosGet.mockImplementation((url) => {
    if (url === VERSIONS)
      return Promise.resolve({ data: { results: versions } });
    if (url === INSTALLS)
      return Promise.resolve({ data: { results: installs } });
    return Promise.reject(new Error(`unexpected ${url}`));
  });
}

const RELEASE = {
  id: "r3",
  name: "support-desk",
  system: false,
  visibility: "private",
};

describe("ReleasePublishingPanel", () => {
  beforeEach(() => {
    axiosGet.mockReset();
    axiosPost.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("shares a private version for an owner or admin creator with plain copy", async () => {
    serve({
      versions: [version(1, true), version(2, true), version(3, false)],
    });
    axiosPost.mockResolvedValue({ data: { version: 3, visibility: "org" } });
    render(<ReleasePublishingPanel release={RELEASE} canPublish />);

    expect(
      await screen.findByText(
        "Everyone in your organization can use this exact version. It can't be changed after sharing.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Share with organization" }),
    );
    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-releases/publishing/publish/",
        { release_id: "r3" },
      ),
    );
  });

  it("hides sharing from members, non-creators, already-shared versions, and system releases", async () => {
    serve({ versions: [version(1, true)] });
    const { unmount } = render(<ReleasePublishingPanel release={RELEASE} />);
    await screen.findByRole("button", { name: "Install version" });
    expect(
      screen.queryByRole("button", { name: "Share with organization" }),
    ).not.toBeInTheDocument();
    unmount();

    const nonCreator = render(
      <ReleasePublishingPanel
        release={{ ...RELEASE, created_by_me: false }}
        canPublish
      />,
    );
    await screen.findByRole("button", { name: "Install version" });
    expect(
      screen.queryByRole("button", { name: "Share with organization" }),
    ).not.toBeInTheDocument();
    nonCreator.unmount();

    const nonCreatorEntry = render(
      <ReleasePublishingPanel
        release={RELEASE}
        entry={{ is_creator: false }}
        canPublish
      />,
    );
    await screen.findByRole("button", { name: "Install version" });
    expect(
      screen.queryByRole("button", { name: "Share with organization" }),
    ).not.toBeInTheDocument();
    nonCreatorEntry.unmount();

    const alreadyShared = render(
      <ReleasePublishingPanel
        release={{ ...RELEASE, visibility: "org" }}
        canPublish
      />,
    );
    await screen.findByRole("button", { name: "Install version" });
    expect(
      screen.queryByRole("button", { name: "Share with organization" }),
    ).not.toBeInTheDocument();
    alreadyShared.unmount();

    render(
      <ReleasePublishingPanel
        release={{ ...RELEASE, system: true }}
        canPublish
      />,
    );
    expect(
      screen.queryByTestId("release-publishing-panel"),
    ).not.toBeInTheDocument();
  });

  it("collapses behind a Sharing & versions toggle when collapsible is true", async () => {
    serve({ versions: [version(1, true), version(3, false)] });
    render(<ReleasePublishingPanel release={RELEASE} canPublish collapsible />);

    const toggle = await screen.findByTestId("sharing-and-versions-toggle");
    expect(toggle).toHaveTextContent("Sharing & versions");
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    expect(
      screen.queryByRole("button", { name: "Share with organization" }),
    ).not.toBeInTheDocument();

    fireEvent.click(toggle);
    expect(toggle).toHaveAttribute("aria-expanded", "true");
    expect(
      await screen.findByRole("button", { name: "Share with organization" }),
    ).toBeInTheDocument();
  });

  it("installs the picked version alongside one already installed", async () => {
    serve({
      versions: [version(1, true), version(2, true)],
      installs: [{ id: "i1", version: 1, release_id: "r1" }],
    });
    axiosPost.mockResolvedValue({ data: { version: 2 } });
    render(<ReleasePublishingPanel release={RELEASE} />);

    const button = await screen.findByRole("button", {
      name: "Install version",
    });
    await waitFor(() => expect(button).not.toBeDisabled());
    fireEvent.click(button);
    await waitFor(() =>
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/harness-releases/publishing/install/",
        { name: "support-desk", version: 2 },
      ),
    );
  });

  it("disables install for a version that is already installed", async () => {
    serve({
      versions: [version(1, true)],
      installs: [{ id: "i1", version: 1, release_id: "r1" }],
    });
    render(<ReleasePublishingPanel release={RELEASE} />);
    const button = await screen.findByRole("button", {
      name: "Install version",
    });
    await waitFor(() => expect(button).toBeDisabled());
  });


  it("lets teammates switch between installed workspace versions when onUseInstall is provided", async () => {
    const onUseInstall = vi.fn();
    serve({
      versions: [version(1, true), version(2, true)],
      installs: [
        {
          id: "i1",
          version: 1,
          release_id: "r1",
          can_run: true,
          release: { id: "r1", digest: "sha256:" + "a".repeat(64) },
        },
        {
          id: "i2",
          version: 2,
          release_id: "r2",
          can_run: true,
          release: { id: "r2", digest: "sha256:" + "b".repeat(64) },
        },
      ],
    });
    render(
      <ReleasePublishingPanel
        release={RELEASE}
        activeReleaseId="r2"
        onUseInstall={onUseInstall}
      />,
    );

    expect(
      await screen.findByTestId("installed-release-versions"),
    ).toBeInTheDocument();
    const useV1 = await screen.findByRole("button", { name: "Use v1" });
    const usingV2 = await screen.findByRole("button", { name: "Using v2" });
    expect(usingV2).toBeDisabled();
    fireEvent.click(useV1);
    expect(onUseInstall).toHaveBeenCalledWith(
      expect.objectContaining({ version: 1, release_id: "r1" }),
    );
  });
});
