import React from "react";
import {
  act,
  configure,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { Link } from "react-router-dom";
import { afterAll, describe, expect, it, vi } from "vitest";

import { capabilitiesAnswer } from "src/sections/omega/shell/__tests__/rollout-answer";

import official from "../__fixtures__/entry-official.json";
import meMaintainer from "../__fixtures__/me-maintainer.json";
import meUser from "../__fixtures__/me-user.json";
import HubEntryPage from "../HubEntryPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));
vi.mock("src/config-global", () => ({ HOST_API: "http://localhost:8000" }));

// After a yank the page reads the entry and then the version. On a busy machine that takes longer
// than the one second a query waits by default.
configure({ asyncUtilTimeout: 5000 });
afterAll(() => configure({ asyncUtilTimeout: 1000 }));

const ENTRY = "/omega-hub/v1/entries/future-agi/first-agent";
const REVIEW = "/omega-hub/v1/review/versions/future-agi/first-agent/1.0.0";
const REVIEW_ALL = "/omega-hub/v1/review/versions/future-agi/first-agent";
const AT = "/dashboard/hub/future-agi/first-agent";
const YANKED = {
  ...official.latest,
  status: "yanked",
  yankedReason: "Prints a key in its log.",
};
const row = ({ version, status, yankedReason = null }) => ({
  version,
  status,
  yankedReason,
  publishedAt: "2026-11-02T10:00:00Z",
  notes: "",
  digest: null,
  rulesVersion: 1,
});
const OWNER = { ...meUser, publishers: [{ handle: "future-agi" }] };

// The entry with one approved version, or, after a yank, with none.
function serve({ me = meUser, yanked = false, older = [], extra = [] } = {}) {
  const entry = structuredClone(official);
  const version = yanked ? YANKED : official.latest;
  respond([
    ...extra,
    ["get", "/api/capabilities/", capabilitiesAnswer({ parts: [] })],
    [
      "get",
      ENTRY,
      { ...entry, latest: yanked ? null : entry.latest, latestVersion: null },
    ],
    ["get", `${ENTRY}/versions`, [row(version), ...older.map(row)]],
    ["get", `${ENTRY}/versions/1.0.0`, version],
    ["get", `${ENTRY}/remixes`, []],
    ["get", "/omega-hub/v1/me", me],
    ["get", /^\/omega-hub\/v1\/publishers\//, entry.publisher],
  ]);
}
const open = (at = AT) =>
  renderAt(<HubEntryPage />, {
    path: "/dashboard/hub/:publisher/:name/:tab?",
    at,
  });
const openMore = async () => {
  fireEvent.click(await screen.findByTestId("hub-more-button"));
  return screen.findByRole("menu");
};
const pick = async (name) => {
  const menu = await openMore();
  fireEvent.click(await within(menu).findByRole("menuitem", { name }));
  return screen.findByRole("dialog");
};
const posts = () => calls.filter((call) => call.method === "post");

describe("an entry whose every version was yanked", () => {
  it("shows the yanked version and its reason instead of loading for ever", async () => {
    serve({ yanked: true });
    open();
    const notice = await screen.findByTestId("hub-yanked-notice");
    expect(notice).toHaveTextContent("Version 1.0.0 was yanked");
    expect(notice).toHaveTextContent("Prints a key in its log.");
    expect(notice).toHaveTextContent("This entry has no other version to use.");
    expect(screen.queryByTestId("hub-loading")).toBeNull();
  });

  it("says that there is no other one, also with older yanked versions", async () => {
    const older = [{ version: "0.9.0", status: "yanked" }];
    serve({ yanked: true, older });
    open();
    expect(await screen.findByTestId("hub-yanked-notice")).toHaveTextContent(
      "This entry has no other version to use.",
    );
  });

  it("says so when there is no version at all", async () => {
    serve({ yanked: true, extra: [["get", `${ENTRY}/versions`, []]] });
    open();
    expect(
      await screen.findByTestId("hub-entry-no-version"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("hub-loading")).toBeNull();
  });

  it("offers to try again when the version list fails", async () => {
    serve({
      yanked: true,
      extra: [
        ["get", `${ENTRY}/versions`, { error: { message: "Refused" } }, 400],
      ],
    });
    open();
    expect(
      await screen.findByText("The version list did not load"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });
});

describe("a publisher takes back what they published", () => {
  it("offers nothing to other people", async () => {
    serve({ me: { ...meUser, publishers: [{ handle: "someone-else" }] } });
    open();
    const menu = await openMore();
    await waitFor(() =>
      expect(calls.some((call) => call.path.endsWith("/me"))).toBe(true),
    );
    expect(within(menu).queryByText("Publisher")).toBeNull();
    expect(within(menu).queryByRole("menuitem", { name: /Yank/ })).toBeNull();
    expect(within(menu).queryByRole("menuitem", { name: /Unlist/ })).toBeNull();
  });

  it("yanks a version with a public reason, after saying what cannot be undone", async () => {
    serve({
      me: OWNER,
      extra: [["post", `${ENTRY}/versions/1.0.0/yank`, { status: "yanked" }]],
    });
    open();
    const dialog = await pick("Yank version 1.0.0");
    expect(dialog).toHaveTextContent("You cannot undo this yourself");
    expect(dialog).toHaveTextContent("replace any key it holds");
    const button = within(dialog).getByRole("button", { name: "Yank" });
    const reason = within(dialog).getByLabelText("Public reason");
    fireEvent.change(reason, { target: { value: "bad" } });
    expect(button).toBeDisabled();
    fireEvent.change(reason, { target: { value: "  It holds a key. " } });
    fireEvent.click(button);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posts()).toEqual([
      expect.objectContaining({
        path: `${ENTRY}/versions/1.0.0/yank`,
        data: { reason: "It holds a key." },
      }),
    ]);
  });

  it.each([
    ["the publisher", OWNER, `${ENTRY}/versions/1.1.0/yank`],
    ["a maintainer", meMaintainer, `${REVIEW_ALL}/1.1.0/yank`],
  ])(
    "stays on the version that %s took back, not on an older one",
    async (_who, me, path) => {
      const newest = { ...official.latest, version: "1.1.0" };
      const taken = { ...YANKED, version: "1.1.0" };
      let yanked = false;
      const answer = (latest) => ({ ...structuredClone(official), latest });
      serve({
        me,
        extra: [
          [
            "post",
            path,
            () => {
              yanked = true;
              return { status: "yanked" };
            },
          ],
          ["get", ENTRY, () => answer(yanked ? official.latest : newest)],
          ["get", `${ENTRY}/versions/1.1.0`, () => (yanked ? taken : newest)],
        ],
      });
      open();
      const dialog = await pick("Yank version 1.1.0");
      fireEvent.change(within(dialog).getByLabelText("Public reason"), {
        target: { value: "It holds a key." },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Yank" }));
      const notice = await screen.findByTestId("hub-yanked-notice");
      expect(notice).toHaveTextContent("Version 1.1.0 was yanked");
      expect(notice).not.toHaveTextContent("no other version");
      await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
      const menu = await openMore();
      expect(
        within(menu).queryByRole("menuitem", { name: /^Yank version/ }),
      ).toBeNull();
    },
  );

  it.each([
    ["the publisher", OWNER, `${ENTRY}/versions/1.1.0/yank`],
    ["a maintainer", meMaintainer, `${REVIEW_ALL}/1.1.0/yank`],
  ])(
    "reads the page again when somebody was faster than %s, and keeps the box",
    async (_who, me, path) => {
      const newest = { ...official.latest, version: "1.1.0" };
      let yanked = false;
      serve({
        me,
        extra: [
          [
            "post",
            path,
            () => {
              yanked = true;
              throw Object.assign(new Error("refused"), {
                error: {
                  code: "OMEGA_HUB_BAD_STATE",
                  message: "This version is already yanked.",
                },
                statusCode: 409,
              });
            },
          ],
          [
            "get",
            ENTRY,
            () => ({ ...official, latest: yanked ? official.latest : newest }),
          ],
          ["get", `${ENTRY}/versions/1.1.0`, newest],
        ],
      });
      open();
      const dialog = await pick("Yank version 1.1.0");
      fireEvent.change(within(dialog).getByLabelText("Public reason"), {
        target: { value: "It holds a key." },
      });
      const button = within(dialog).getByRole("button", { name: "Yank" });
      fireEvent.click(button);
      expect(await within(dialog).findByRole("alert")).toHaveTextContent(
        "This version is already yanked.",
      );
      // Behind the box the page is on the version that is left.
      await waitFor(() =>
        expect(screen.getByTestId("hub-entry")).not.toHaveTextContent("1.1.0"),
      );
      expect(dialog).toHaveTextContent("first-agent@1.1.0?");
      fireEvent.click(button);
      await waitFor(() => expect(posts()).toHaveLength(2));
      expect(posts().map((call) => call.path)).toEqual([path, path]);
    },
  );

  it.each([
    ["the Hub", "/dashboard/hub?kind=agent", "/dashboard/hub?kind=agent"],
    ["another tab", `${AT}/files`, `${AT}/files?version=1.0.0`],
  ])(
    "leaves a person where they are who went to %s before the answer",
    async (_where, to, after) => {
      let answer;
      serve({
        me: OWNER,
        extra: [
          [
            "post",
            `${ENTRY}/versions/1.0.0/yank`,
            () =>
              new Promise((resolve) => {
                answer = () => resolve({ status: "yanked" });
              }),
          ],
        ],
      });
      renderAt(
        <>
          <HubEntryPage />
          <Link to={to}>Go away</Link>
        </>,
        { path: "/dashboard/hub/:publisher/:name/:tab?", at: `${AT}/versions` },
      );
      const dialog = await pick("Yank version 1.0.0");
      fireEvent.change(within(dialog).getByLabelText("Public reason"), {
        target: { value: "It holds a key." },
      });
      fireEvent.click(within(dialog).getByRole("button", { name: "Yank" }));
      await waitFor(() => expect(answer).toBeTypeOf("function"));
      fireEvent.click(screen.getByText("Go away"));
      const address = () => screen.getByTestId("location").textContent;
      await waitFor(() => expect(address()).toBe(to));
      await act(async () => {
        answer();
        await new Promise((resolve) => {
          setTimeout(resolve, 300);
        });
      });
      expect(address()).toBe(after);
    },
  );

  it.each([
    ["stays where they went", "/dashboard/hub?kind=agent"],
    ["goes on to the new address", null],
  ])("after a move a person %s", async (_what, to) => {
    let answer;
    const moved = { ref: "future-agi/weather-agent", status: "listed" };
    serve({
      me: meMaintainer,
      extra: [
        [
          "post",
          "/omega-hub/v1/review/entries/future-agi/first-agent/move",
          () =>
            new Promise((resolve) => {
              answer = () => resolve(moved);
            }),
        ],
      ],
    });
    renderAt(
      <>
        <HubEntryPage />
        <Link to={to || AT}>Go away</Link>
      </>,
      { path: "/dashboard/hub/:publisher/:name/:tab?", at: AT },
    );
    const dialog = await pick("Move or rename");
    fireEvent.change(within(dialog).getByLabelText("New name (optional)"), {
      target: { value: "weather-agent" },
    });
    fireEvent.change(within(dialog).getByLabelText(/^Note/), {
      target: { value: "The publisher asked for it." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Move" }));
    await waitFor(() => expect(answer).toBeTypeOf("function"));
    const address = () => screen.getByTestId("location").textContent;
    if (to) {
      fireEvent.click(screen.getByText("Go away"));
      await waitFor(() => expect(address()).toBe(to));
    }
    await act(async () => {
      answer();
      await new Promise((resolve) => {
        setTimeout(resolve, 300);
      });
    });
    expect(address()).toBe(to || "/dashboard/hub/future-agi/weather-agent");
  });

  it("still speaks of the yank while its box closes", async () => {
    let yanked = false;
    serve({
      me: OWNER,
      extra: [
        [
          "post",
          `${ENTRY}/versions/1.0.0/yank`,
          () => {
            yanked = true;
            return { status: "yanked" };
          },
        ],
        ["get", ENTRY, () => (yanked ? { ...official, latest: null } : official)],
      ],
    });
    open();
    const dialog = await pick("Yank version 1.0.0");
    const seen = new Set();
    const watch = new MutationObserver(() => {
      if (dialog.isConnected) seen.add(dialog.textContent);
    });
    watch.observe(dialog, {
      childList: true,
      subtree: true,
      characterData: true,
    });
    fireEvent.change(within(dialog).getByLabelText("Public reason"), {
      target: { value: "It holds a key." },
    });
    fireEvent.click(within(dialog).getByRole("button", { name: "Yank" }));
    await waitFor(() => expect(dialog.isConnected).toBe(false));
    watch.disconnect();
    expect(dialog).toHaveTextContent("Yank version future-agi/first-agent@1.0.0?");
    expect([...seen].filter((text) => /Unlist|undefined/.test(text))).toEqual([]);
    expect(posts()).toHaveLength(1);
  });

  it("unlists the entry, and keeps the box open when the server refuses", async () => {
    serve({
      me: OWNER,
      extra: [
        ["post", `${ENTRY}/unlist`, { error: { message: "Not now." } }, 409],
      ],
    });
    open();
    const dialog = await pick("Unlist this entry");
    expect(dialog).toHaveTextContent("Unlist future-agi/first-agent?");
    expect(dialog).toHaveTextContent("publishing a new version lists it again");
    expect(dialog).toHaveTextContent("yank a bad version before you unlist");
    fireEvent.click(within(dialog).getByRole("button", { name: "Unlist" }));
    expect(await within(dialog).findByRole("alert")).toBeInTheDocument();
    expect(posts().map((call) => call.path)).toEqual([`${ENTRY}/unlist`]);
  });

  it("does not offer to yank a version that is already yanked", async () => {
    serve({ me: OWNER, yanked: true });
    open();
    await screen.findByTestId("hub-yanked-notice");
    const menu = await openMore();
    expect(
      await within(menu).findByRole("menuitem", { name: "Unlist this entry" }),
    ).toBeInTheDocument();
    expect(within(menu).queryByRole("menuitem", { name: /Yank/ })).toBeNull();
  });
});

describe("a maintainer undoes a yank", () => {
  it("offers the undo in place of the yank, with a private note", async () => {
    serve({
      me: meMaintainer,
      yanked: true,
      extra: [["post", `${REVIEW}/unyank`, { status: "approved" }]],
    });
    open();
    await screen.findByTestId("hub-yanked-notice");
    const dialog = await pick("Undo the yank of 1.0.0");
    expect(screen.queryByRole("menuitem", { name: /Yank version/ })).toBeNull();
    expect(dialog).toHaveTextContent(
      "It was yanked for this reason: Prints a key in its log.",
    );
    const button = within(dialog).getByRole("button", {
      name: "Undo the yank",
    });
    expect(button).toBeDisabled();
    fireEvent.change(within(dialog).getByLabelText("Note (private)"), {
      target: { value: "Wrong version." },
    });
    fireEvent.click(button);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posts()).toEqual([
      expect.objectContaining({
        path: `${REVIEW}/unyank`,
        data: { note: "Wrong version." },
      }),
    ]);
  });

  it("reads the page again when somebody else was faster", async () => {
    let undone = false;
    serve({
      me: meMaintainer,
      yanked: true,
      extra: [
        [
          "post",
          `${REVIEW}/unyank`,
          () => {
            undone = true;
            throw Object.assign(new Error("refused"), {
              error: {
                code: "OMEGA_HUB_BAD_STATE",
                message: "This version is not yanked.",
              },
              statusCode: 409,
            });
          },
        ],
        [
          "get",
          ENTRY,
          () => ({ ...official, latest: undone ? official.latest : null }),
        ],
      ],
    });
    open();
    await screen.findByTestId("hub-yanked-notice");
    const dialog = await pick("Undo the yank of 1.0.0");
    fireEvent.change(within(dialog).getByLabelText("Note (private)"), {
      target: { value: "Wrong version." },
    });
    fireEvent.click(
      within(dialog).getByRole("button", { name: "Undo the yank" }),
    );
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(
      "This version is not yanked.",
    );
    await waitFor(() =>
      expect(screen.queryByTestId("hub-yanked-notice")).toBeNull(),
    );
  });

  it("says before a yank who can undo it", async () => {
    serve({ me: meMaintainer });
    open();
    const dialog = await pick("Yank version 1.0.0");
    expect(dialog).toHaveTextContent("A maintainer can undo it in More");
  });
});
