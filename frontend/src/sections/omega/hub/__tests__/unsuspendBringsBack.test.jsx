import React from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import me from "../__fixtures__/me-maintainer.json";
import HubPublishersReviewPage from "../HubPublishersReviewPage";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

// Unsuspend offers to bring back what the suspension removed: ticked, with
// the names, and never done without saying so.

const BASE = "/omega-hub/v1/review/publishers";
const maker = (removedBySuspension, tooLateToBringBack = []) => ({
  handle: "maker",
  displayName: "Maker",
  tier: "community",
  suspended: true,
  removedBySuspension,
  tooLateToBringBack,
});
const posted = () => calls.find((call) => call.method === "post")?.data;

async function pressUnsuspend(names, tooLate, blockedFromComingBack, more) {
  let current = { ...maker(names, tooLate), blockedFromComingBack, ...more };
  respond([
    ["get", "/omega-hub/v1/me", me],
    ["get", BASE, () => [current]],
    [
      "post",
      `${BASE}/maker/unsuspend`,
      () => {
        current = { ...maker([]), suspended: false };
        return current;
      },
    ],
  ]);
  renderAt(<HubPublishersReviewPage />);
  const row = await screen.findByTestId("hub-publisher-review-row");
  fireEvent.change(within(row).getByLabelText("Note (not saved)"), {
    target: { value: "The wrong publisher." },
  });
  fireEvent.click(within(row).getByRole("button", { name: "Unsuspend" }));
}

describe("Suspend", () => {
  it("says until when the entries can come back", async () => {
    respond([
      ["get", "/omega-hub/v1/me", me],
      ["get", BASE, [{ ...maker([]), suspended: false }]],
    ]);
    renderAt(<HubPublishersReviewPage />);
    const row = await screen.findByTestId("hub-publisher-review-row");
    fireEvent.change(within(row).getByLabelText("Note (private)"), {
      target: { value: "Spam." },
    });
    fireEvent.click(within(row).getByRole("button", { name: "Suspend" }));
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "when you end the suspension within 90 days. After that their files may be deleted, and nothing comes back by itself.",
    );
    expect(posted()).toBeUndefined();
  });
});

describe("Unsuspend", () => {
  it.each([
    [["first-agent"], ["notes-plugin"], true],
    [[], ["notes-plugin"], undefined],
  ])(
    "names an entry whose files are blocked, beside %j",
    async (names, blocked, asked) => {
      await pressUnsuspend(names, [], blocked);
      const box = await screen.findByRole("dialog");
      expect(box).toHaveTextContent(
        "One entry stays removed, because its files are on the blocklist: notes-plugin. Look at the block on the Blocklist page and lift it only when it is wrong. Otherwise restore the entry on its page later: a blocked version stays off the Hub then.",
      );
      expect(within(box).queryAllByRole("checkbox")).toHaveLength(names.length);
      fireEvent.click(within(box).getByRole("button", { name: /Unsuspend/ }));
      await waitFor(() => expect(posted()).toBeDefined());
      expect(posted().restoreEntries).toBe(asked);
    },
  );

  it("names the removed entries and brings them back by default", async () => {
    await pressUnsuspend(["first-agent", "notes-plugin"]);
    const box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent("first-agent, notes-plugin");
    expect(box).toHaveTextContent(
      "may be deleted 90 days after the suspension began. Then nothing comes back by itself.",
    );
    expect(
      within(box).getByLabelText(
        "Bring back the 2 entries that the suspension removed",
      ),
    ).toBeChecked();
    expect(posted()).toBeUndefined();
    fireEvent.click(
      within(box).getByRole("button", { name: "Unsuspend publisher" }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    expect(posted()).toEqual({
      note: "The wrong publisher.",
      shownEntries: ["first-agent", "notes-plugin"],
      restoreEntries: true,
    });
  });

  it("leaves them removed when the box is cleared", async () => {
    await pressUnsuspend(["first-agent"]);
    const box = await screen.findByRole("dialog");
    fireEvent.click(
      within(box).getByLabelText(
        "Bring back the entry that the suspension removed",
      ),
    );
    fireEvent.click(
      within(box).getByRole("button", { name: "Unsuspend publisher" }),
    );
    await waitFor(() => expect(posted()?.restoreEntries).toBe(false));
  });

  it("says what else comes back, and what is free after this", async () => {
    await pressUnsuspend(["first-agent"], [], [], {
      blockedYankedVersions: ["first-agent 1.0.0"],
      freeAfterThis: ["d-test/first-agent"],
    });
    const box = await screen.findByRole("dialog");
    const yanked =
      "Yanked version with files on the blocklist: first-agent 1.0.0. It stays off the Hub until the block is lifted.";
    const free =
      "One entry with the same files stayed removed only because of this suspension: d-test/first-agent. After this, restore it on its page.";
    const held =
      "The files of one other entry stay blocked while the entry above stays removed: d-test/first-agent.";
    expect(box).toHaveTextContent(yanked);
    expect(box).toHaveTextContent(free);
    expect(box).not.toHaveTextContent(held);
    // Nothing comes back without the tick.
    fireEvent.click(within(box).getByRole("checkbox"));
    expect(box).not.toHaveTextContent(yanked);
    expect(box).not.toHaveTextContent(free);
    expect(box).toHaveTextContent(held);
  });

  it("names what is free when nothing of this publisher comes back", async () => {
    await pressUnsuspend([], [], ["notes-plugin"], {
      freeAfterThis: ["d-test/first-agent"],
      freeIfLeftRemoved: ["d-test/first-agent"],
    });
    const box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent(
      "One entry with the same files stayed removed only because of this suspension: d-test/first-agent.",
    );
    expect(within(box).queryByRole("checkbox")).toBeNull();
  });

  it("names an entry that waits for another suspension", async () => {
    await pressUnsuspend([], [], [], {
      waitingElsewhere: ["d-test/first-agent"],
    });
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "One entry was moved to a publisher that is suspended too: d-test/first-agent. You can bring it back when that suspension ends.",
    );
  });

  it("shows the new list when the server refuses the old one", async () => {
    let current = { ...maker([]), blockedFromComingBack: ["notes-plugin"] };
    respond([
      ["get", "/omega-hub/v1/me", me],
      ["get", BASE, () => [current]],
      [
        "post",
        `${BASE}/maker/unsuspend`,
        () => {
          current = maker(["notes-plugin"]);
          throw Object.assign(new Error("refused"), {
            error: { code: "OMEGA_HUB_BAD_STATE", message: "It has changed." },
            statusCode: 409,
          });
        },
      ],
    ]);
    renderAt(<HubPublishersReviewPage />);
    const row = await screen.findByTestId("hub-publisher-review-row");
    fireEvent.change(within(row).getByLabelText("Note (not saved)"), {
      target: { value: "The wrong publisher." },
    });
    fireEvent.click(within(row).getByRole("button", { name: "Unsuspend" }));
    const box = await screen.findByRole("dialog");
    expect(within(box).queryByRole("checkbox")).toBeNull();
    const end = () =>
      fireEvent.click(
        within(box).getByRole("button", { name: "Unsuspend publisher" }),
      );
    end();
    expect(await within(box).findByRole("alert")).toHaveTextContent(
      "It has changed.",
    );
    expect(
      await within(box).findByLabelText(
        "Bring back the entry that the suspension removed",
      ),
    ).toBeChecked();
    end();
    await waitFor(() =>
      expect(calls.filter((call) => call.method === "post").at(-1).data).toEqual(
        {
          note: "The wrong publisher.",
          shownEntries: ["notes-plugin"],
          restoreEntries: true,
        },
      ),
    );
  });

  it("needs no box when nothing was removed", async () => {
    await pressUnsuspend([]);
    await waitFor(() =>
      expect(posted()).toEqual({
        note: "The wrong publisher.",
        shownEntries: [],
      }),
    );
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("says which entries it is too late for", async () => {
    await pressUnsuspend([], ["first-agent", "notes-plugin"]);
    const box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent(
      "the files of the 2 entries that it removed may be deleted. They stay removed: first-agent, notes-plugin",
    );
    expect(within(box).queryByRole("checkbox")).toBeNull();
    fireEvent.click(
      within(box).getByRole("button", { name: "Unsuspend publisher" }),
    );
    await waitFor(() =>
      expect(posted()).toEqual({
        note: "The wrong publisher.",
        shownEntries: [],
      }),
    );
  });

  it("shortens a long list of names", async () => {
    await pressUnsuspend(Array.from({ length: 11 }, (_, i) => `entry-${i}`));
    expect(await screen.findByRole("dialog")).toHaveTextContent(
      "entry-7 and 3 more",
    );
  });
});
