// Future AGI's Skills handed to the Console: who may ask, what is read with
// the person's own session, and what goes back to the frame.
import React, { useRef } from "react";
import { act, render, screen } from "@testing-library/react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";

import { useHostSkillsMessages } from "../use-host-skills";

const scope = vi.hoisted(() => ({ org: "org-1", workspace: "ws-1" }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: scope.org }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: scope.workspace }),
}));

const CONSOLE = "https://console.example.test";
const ID = "5b0f3f0c-7a55-4b1e-9d0a-0c6a2f7f1b11";
const HEADERS = { "X-Organization-Id": "org-1", "X-Workspace-Id": "ws-1" };
const ROW = {
  id: ID,
  name: "refund-policy",
  description: "Use for refund questions.",
  tags: ["support"],
  labels: [
    { name: "production", version: 2, version_id: "v-2", can_move: true },
  ],
  latest_version: 3,
  updated_at: "2026-12-30T10:00:00Z",
  updated_by: { id: "u-1", name: "Ada", email: "ada@example.test" },
};
// As SkillVersionView answers; the file read below serves its SKILL.md.
const VERSION = { id: "v-2", number: 2, digest: "sha256:a", file_count: 3 };
const TEXT = "---\nname: refund-policy\n---\nAnswer politely.\n";
const answerOf = (result) => ({ data: { status: true, result } });
const pageOf = (results, count = results.length) =>
  answerOf({
    results,
    count,
    page: 1,
    page_size: 25,
    total_pages: 1,
  });
const fileOf = (text) =>
  answerOf({
    path: "SKILL.md",
    offset: 0,
    text,
    sha256: "a",
    total_chars: text.length,
    size_bytes: text.length,
    eof: true,
    next_offset: null,
  });
const failure = (statusCode) => Object.assign(new Error("no"), { statusCode });

function Host({ enabled }) {
  const containerRef = useRef(null);
  useHostSkillsMessages({ containerRef, expectedOrigin: CONSOLE, enabled });
  return (
    <div ref={containerRef}>
      <iframe title="Console" data-testid="omega-embed-frame" />
    </div>
  );
}
Host.propTypes = { enabled: PropTypes.bool.isRequired };

let posted;
const open = ({ enabled = true } = {}) => {
  const view = render(<Host enabled={enabled} />);
  posted = [];
  vi.spyOn(
    screen.getByTestId("omega-embed-frame").contentWindow,
    "postMessage",
  ).mockImplementation((message, origin) => posted.push({ message, origin }));
  return view;
};
const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
const ask = (data, { origin = CONSOLE, source } = {}) =>
  act(async () => {
    window.dispatchEvent(
      new MessageEvent("message", {
        data,
        origin,
        source: source ?? screen.getByTestId("omega-embed-frame").contentWindow,
      }),
    );
    await flush();
  });
const LIST = { type: "embed.skills.list", requestId: "r-1" };
const READ = { type: "embed.skills.read", requestId: "r-2", skillId: ID };
const nothingRead = () => {
  expect(axios.post).not.toHaveBeenCalled();
  expect(axios.get).not.toHaveBeenCalled();
};

beforeEach(() => {
  Object.assign(scope, { org: "org-1", workspace: "ws-1" });
  vi.spyOn(axios, "post").mockResolvedValue(pageOf([ROW]));
  vi.spyOn(axios, "get").mockImplementation(async (url) =>
    url.endsWith("/files/")
      ? fileOf(TEXT)
      : answerOf(url.includes("/versions/") ? VERSION : ROW),
  );
});
afterEach(() => vi.restoreAllMocks());

describe("embed.skills.list", () => {
  it("answers with the workspace's skills, to the Console's origin only", async () => {
    open();
    await ask({ ...LIST, query: "  refund ", pageSize: 10 });

    expect(axios.post).toHaveBeenCalledExactlyOnceWith(
      "/model-hub/skills/search/",
      { page: 1, page_size: 10, search: "refund" },
      { signal: expect.any(AbortSignal), headers: HEADERS },
    );
    expect(posted).toEqual([
      {
        origin: CONSOLE,
        message: {
          type: "embed.skills.list.result",
          requestId: "r-1",
          ok: true,
          skills: [
            {
              id: ID,
              slug: "refund-policy",
              name: "refund-policy",
              description: "Use for refund questions.",
              tags: ["support"],
              labels: [{ name: "production", version: 2 }],
              updatedAt: "2026-12-30T10:00:00Z",
              version: 2,
              versionSource: "production",
            },
          ],
          total: 1,
          manageUrl: "/dashboard/skills",
        },
      },
    ]);
  });

  it("names the latest version while none is in production, and none before a publish", async () => {
    axios.post.mockResolvedValue(
      pageOf([
        { ...ROW, labels: [] },
        { ...ROW, labels: [], latest_version: null },
      ]),
    );
    open();
    await ask(LIST);
    const [latest, unpublished] = posted[0].message.skills;
    expect(latest).toMatchObject({ version: 3, versionSource: "latest" });
    expect(unpublished.version).toBeNull();
    expect(unpublished).not.toHaveProperty("versionSource");
  });

  it("says how many skills match when it lists only some", async () => {
    axios.post.mockResolvedValue(pageOf([ROW], 140));
    open();
    await ask({ ...LIST, pageSize: 1 });
    expect(posted[0].message.skills).toHaveLength(1);
    expect(posted[0].message.total).toBe(140);
  });

  it.each([
    [undefined, 25],
    ["10", 25],
    [0, 1],
    [5000, 100],
  ])("reads page size %j as %i", async (pageSize, sent) => {
    open();
    await ask({ ...LIST, pageSize });
    expect(axios.post.mock.lastCall[1]).toEqual({ page: 1, page_size: sent });
  });

  it.each([
    [403, "not_allowed"],
    [404, "not_found"],
    [500, "unavailable"],
    [undefined, "unavailable"],
  ])("says so when the API answers %s", async (status, error) => {
    axios.post.mockRejectedValue(failure(status));
    open();
    await ask(LIST);
    expect(posted.map((entry) => entry.message)).toEqual([
      { type: "embed.skills.list.result", requestId: "r-1", ok: false, error },
    ]);
  });
});

describe("embed.skills.read", () => {
  it("answers with the production version's SKILL.md", async () => {
    open();
    await ask(READ);

    expect(axios.get.mock.calls.map(([url]) => url)).toEqual([
      `/model-hub/skills/${ID}/`,
      `/model-hub/skills/${ID}/versions/2/files/`,
      `/model-hub/skills/${ID}/versions/2/`,
    ]);
    axios.get.mock.calls.forEach(([, config]) =>
      expect(config.headers).toEqual(HEADERS),
    );
    expect(posted).toEqual([
      {
        origin: CONSOLE,
        message: {
          type: "embed.skills.read.result",
          requestId: "r-2",
          ok: true,
          skill: {
            id: ID,
            slug: "refund-policy",
            name: "refund-policy",
            description: "Use for refund questions.",
            content: TEXT,
            version: 2,
            versionSource: "production",
            additionalFileCount: 2,
            detailUrl: `/dashboard/skills/${ID}`,
          },
        },
      },
    ]);
  });

  it("reads the latest version, and says so, while none is in production", async () => {
    axios.get.mockImplementation(async (url) => {
      if (url.endsWith("/files/")) return fileOf(TEXT);
      if (url.endsWith("/versions/3/"))
        return answerOf({ ...VERSION, number: 3, file_count: 1 });
      return answerOf({ ...ROW, labels: [] });
    });
    open();
    await ask(READ);
    expect(posted[0].message.skill).toMatchObject({
      content: TEXT,
      version: 3,
      versionSource: "latest",
      additionalFileCount: 0,
    });
  });

  const refusal = (error) => ({
    type: "embed.skills.read.result",
    requestId: "r-2",
    ok: false,
    error,
  });

  it("asks the API nothing for an id that is not a skill's", async () => {
    open();
    for (const skillId of [undefined, 7, "", "new", "../contexts", `${ID}/x`])
      await ask({ ...READ, skillId });
    nothingRead();
    expect(posted.map((entry) => entry.message)).toEqual(
      Array(6).fill(refusal("invalid_request")),
    );
  });

  it("says when the skill was never published", async () => {
    axios.get.mockResolvedValue(
      answerOf({ ...ROW, labels: [], latest_version: null }),
    );
    open();
    await ask(READ);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(posted[0].message).toEqual(refusal("not_published"));
  });

  it("says when the skill, or its file, can't be read", async () => {
    open();
    axios.get.mockRejectedValueOnce(failure(404));
    await ask(READ);
    axios.get
      .mockResolvedValueOnce(answerOf(ROW))
      .mockRejectedValueOnce(failure(503))
      .mockResolvedValueOnce(answerOf(VERSION));
    await ask(READ);
    expect(posted.map((entry) => entry.message)).toEqual([
      refusal("not_found"),
      refusal("unavailable"),
    ]);
  });
});

describe("who may ask", () => {
  it.each([LIST, READ])("ignores $type from another origin", async (data) => {
    open();
    await ask(data, { origin: "https://evil.example" });
    await ask(data, { origin: window.location.origin });
    nothingRead();
    expect(posted).toEqual([]);
  });

  it.each([LIST, READ])("ignores $type from another window", async (data) => {
    open();
    await ask(data, { source: window });
    nothingRead();
    expect(posted).toEqual([]);
  });

  it.each([LIST, READ])(
    "reads and answers nothing for $type before the handshake",
    async (data) => {
      const view = open({ enabled: false });
      await ask(data);
      nothingRead();
      expect(posted).toEqual([]);
      view.unmount();
      await act(flush);
      nothingRead();
    },
  );

  it("answers the newest early ask once the frame holds its key", async () => {
    const view = open({ enabled: false });
    await ask({ ...LIST, requestId: "old" });
    await ask({ ...LIST, requestId: "new" });
    await ask(READ, { origin: "https://evil.example" });
    view.rerender(<Host enabled />);
    await act(flush);
    expect(posted.map((entry) => entry.message.requestId)).toEqual(["new"]);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("ignores a request it could not answer by id", async () => {
    open();
    for (const requestId of [undefined, "", 4, "a b", "x".repeat(129)])
      await ask({ ...LIST, requestId });
    await ask("embed.skills.list");
    await ask({ type: "embed.skills.delete", requestId: "r-3" });
    nothingRead();
    expect(posted).toEqual([]);
  });
});

describe("the workspace", () => {
  it("reads nothing until one is known", async () => {
    scope.workspace = null;
    open();
    await ask(LIST);
    nothingRead();
    expect(posted[0].message).toMatchObject({
      ok: false,
      error: "unavailable",
    });
  });

  it("does not show one workspace's skills after a switch to another", async () => {
    let finish;
    axios.post.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const view = open();
    await ask(LIST);
    scope.workspace = "ws-2";
    view.rerender(<Host enabled />);
    await act(async () => {
      finish(pageOf([ROW]));
      await flush();
    });
    expect(posted.map((entry) => entry.message)).toEqual([
      {
        type: "embed.skills.list.result",
        requestId: "r-1",
        ok: false,
        error: "unavailable",
      },
    ]);
  });

  it("stops reading, and stays silent, when the page closes", async () => {
    let finish;
    axios.post.mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const view = open();
    await ask(LIST);
    view.unmount();
    expect(axios.post.mock.lastCall[2].signal.aborted).toBe(true);
    await act(async () => {
      finish(pageOf([ROW]));
      await flush();
    });
    expect(posted).toEqual([]);
  });
});
