// What a person typed or chose is not lost: the note that is still open, the
// publisher of the upload that is answered, the words of a report.
import React, { useState } from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import me from "../__fixtures__/me-maintainer.json";
import review from "../__fixtures__/review-submission.json";
import rules from "../__fixtures__/rules.json";
import ReportDialog from "../components/ReportDialog";
import UploadCard from "../components/UploadCard";
import { REPORT_REASONS, hubPaths } from "../constants";
import HubReviewPage from "../HubReviewPage";
import { notesToSend } from "../lib/decision";
import { calls, respond } from "./mockAxios";
import { renderAt } from "./render";

vi.mock("src/utils/axios", () => import("./mockAxios"));

const id = (value) => screen.getByTestId(value);
const posts = (path) =>
  calls.filter((c) => c.method === "post" && c.path === path).map((c) => c.data);

describe("the note that is still open", () => {
  const typed = { file: "README.md", line: "12", note: " Name the key. " };
  const sent = { file: "README.md", line: 12, note: "Name the key." };
  it("is sent with the added ones, when it has a file and words", () => {
    const first = { file: "main.mjs", line: null, note: "One" };
    expect(notesToSend([first], typed)).toEqual([first, sent]);
    expect(notesToSend([], { ...typed, line: "" })).toEqual([{ ...sent, line: null }]);
    expect(notesToSend([first], { ...typed, note: "  " })).toEqual([first]);
    expect(notesToSend([first], { ...typed, file: "" })).toEqual([first]);
    const thirty = Array.from({ length: 30 }, () => first);
    expect(notesToSend(thirty, typed)).toHaveLength(30);
  });

  it("goes along with a change request", async () => {
    const base = `/omega-hub/v1/review/submissions/${review.id}`;
    const row = {
      ...review,
      status: "in_review",
      previousVersion: null,
      draftDisclosure: review.confirmedDisclosure,
    };
    respond([
      ["get", "/omega-hub/v1/me", me],
      ["get", "/omega-hub/v1/rules", rules],
      ["get", base, row],
      ["get", `${base}/diff`, { diff: null }],
      ["post", `${base}/decision`, {}],
    ]);
    renderAt(<HubReviewPage />, {
      path: "/dashboard/hub/review/:id",
      at: `/dashboard/hub/review/${review.id}`,
    });
    await screen.findAllByTestId("hub-checklist-item");
    fireEvent.click(id("hub-decision-changes-tab"));
    fireEvent.change(id("hub-decision-reason-input"), {
      target: { value: "Please answer the note on the README file below." },
    });
    fireEvent.change(id("hub-change-note-text"), {
      target: { value: "Name the key here." },
    });
    expect(
      screen.getByText("This note is sent with the decision too."),
    ).toBeInTheDocument();
    fireEvent.click(id("hub-decision-submit"));
    await waitFor(() => expect(posts(`${base}/decision`)).toHaveLength(1));
    expect(posts(`${base}/decision`)[0].notes).toEqual([
      expect.objectContaining({ line: null, note: "Name the key here." }),
    ]);
  });
});

const PUBLISHERS = [
  { handle: "boat-notes", displayName: "Boat Notes" },
  { handle: "vadehav-walks", displayName: "Vadehav Walks" },
];

describe("an upload that answers another", () => {
  it("starts with the publisher of that upload and names the entry", () => {
    renderAt(<UploadCard publishers={PUBLISHERS} />, {
      at: hubPaths.answer("vadehav-walks", "harbour-cafe"),
    });
    expect(id("hub-upload-publisher")).toHaveValue("vadehav-walks");
    expect(
      screen.getByText("A new version of vadehav-walks/harbour-cafe."),
    ).toBeInTheDocument();
  });

  it("starts with the first publisher when it answers none", () => {
    renderAt(<UploadCard publishers={PUBLISHERS} />, { at: hubPaths.publish });
    expect(id("hub-upload-publisher")).toHaveValue("boat-notes");
    expect(
      screen.getByText("Entries are published as publisher/name."),
    ).toBeInTheDocument();
  });

  it("chooses nobody when the person cannot publish as that one any more", () => {
    renderAt(<UploadCard publishers={PUBLISHERS} />, {
      at: hubPaths.answer("somebody-else", "x"),
    });
    expect(id("hub-upload-publisher")).toHaveValue("");
    expect(
      screen.getByText(
        "You cannot publish as somebody-else. Choose who to publish as.",
      ),
    ).toBeInTheDocument();
    fireEvent.change(id("hub-upload-publisher"), {
      target: { value: "boat-notes" },
    });
    expect(
      screen.getByText("Entries are published as publisher/name."),
    ).toBeInTheDocument();
  });

  it("is not sent again after it was taken", async () => {
    respond([["post", "/omega-hub/v1/submissions", { id: "one" }]]);
    renderAt(<UploadCard publishers={PUBLISHERS} />);
    const file = new File([new Uint8Array([0x1f, 0x8b])], "a.tar.gz");
    fireEvent.change(id("hub-upload-input"), { target: { files: [file] } });
    fireEvent.click(id("hub-upload-submit"));
    await waitFor(() =>
      expect(id("location")).toHaveTextContent(hubPaths.submission("one")),
    );
    // The card is still there in this test, as in the moment before the next page.
    expect(id("hub-upload-submit")).toBeDisabled();
    fireEvent.click(id("hub-upload-submit"));
    expect(posts("/omega-hub/v1/submissions")).toHaveLength(1);
  });
});

function Report() {
  const [open, setOpen] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        again
      </button>
      <ReportDialog open={open} onClose={() => setOpen(false)} entryRef="a/b" />
    </>
  );
}
const WORDS = "The answer names another city than I asked for.";
const again = () => fireEvent.click(screen.getByText("again"));
const beside = () =>
  fireEvent.click(document.querySelector(".MuiDialog-container"));
const chooseReason = (value) =>
  fireEvent.change(id("hub-report-reason"), { target: { value } });

describe("a report", () => {
  it("keeps its words while the page is open, and waits for a reason", async () => {
    respond([["get", "/omega-hub/v1/rules", rules]]);
    renderAt(<Report />);
    fireEvent.change(id("hub-report-details"), { target: { value: WORDS } });
    expect(id("hub-report-send")).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    again();
    expect(id("hub-report-details")).toHaveValue(WORDS);
    chooseReason(REPORT_REASONS.at(-1).value);
    expect(id("hub-report-send")).toBeEnabled();
  });

  it("stays open while it is sent, so nobody sends it twice", async () => {
    let answer;
    const taken = new Promise((resolve) => (answer = resolve));
    respond([
      ["get", "/omega-hub/v1/rules", rules],
      ["post", "/omega-hub/v1/reports", () => taken],
    ]);
    renderAt(<Report />);
    fireEvent.change(id("hub-report-details"), { target: { value: WORDS } });
    chooseReason("broken");
    fireEvent.click(id("hub-report-send"));
    const cancel = screen.getByRole("button", { name: "Cancel" });
    await waitFor(() => expect(cancel).toBeDisabled());
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    expect(id("hub-report-details")).toHaveValue(WORDS);
    answer({});
    expect(await screen.findByTestId("hub-report-received")).toBeVisible();
    expect(posts("/omega-hub/v1/reports")).toHaveLength(1);
  });

  it("shows that it was received, also after a double click, and starts empty then", async () => {
    respond([
      ["get", "/omega-hub/v1/rules", rules],
      ["post", "/omega-hub/v1/reports", { id: "r", status: "received" }],
    ]);
    renderAt(<Report />);
    fireEvent.change(id("hub-report-details"), { target: { value: WORDS } });
    chooseReason("broken");
    fireEvent.click(id("hub-report-send"));
    await screen.findByTestId("hub-report-received");
    fireEvent.mouseDown(document.querySelector(".MuiDialog-container"));
    beside();
    expect(id("hub-report-received")).toBeInTheDocument();
    expect(posts("/omega-hub/v1/reports")[0]).toMatchObject({
      reason: "broken",
      details: WORDS,
    });
    fireEvent.click(screen.getAllByRole("button", { name: "Close" }).at(-1));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    again();
    expect(id("hub-report-details")).toHaveValue("");
  });
});
