import { afterEach, beforeEach, it, expect, vi } from "vitest";
import {
  cleanup,
  render,
  screen,
  fireEvent,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import InlineClipPlayer from "../InlineClipPlayer";
import { clipPlacement, reservedClipValue } from "../clipPlacement";
import { resolveAttachments } from "../client";
import { spanImage, parent, projectId, readyGrant } from "./fixtures";

vi.mock("../client", () => ({ resolveAttachments: vi.fn() }));

// A projected per-turn audio clip; `extra` overrides reference fields.
const clip = (i, extra = {}) =>
  spanImage(i, {
    reference: {
      modality: "audio",
      mime_type: "audio/wav",
      purpose: "turn_recording",
      ...extra,
    },
  });
const a = clip(0);
const b = clip(1);
const call = clip(2, { purpose: "conversation_recording" });
const uri = (x) => `fi-attachment:${x.reference.occurrence_id}`;
const mapped = (attrs, items) => clipPlacement(attrs, items);
// The clips placed at one attribute path.
const at = (p, ...parts) => p.paths.get(JSON.stringify(parts));

it.each([uri(a), { uri: uri(a) }, JSON.stringify({ uri: uri(a) })])(
  "places the clip an attribute names at its nested path, and any other turn in the fallback",
  (v) => {
    const p = mapped({ nested: [{ clip: v }] }, [a, b, call]);
    expect([...p.paths.keys()]).toEqual(['["nested","0","clip"]']);
    expect(at(p, "nested", "0", "clip")).toEqual([a]);
    expect(p.fallback).toEqual([b]);
  },
);

it("reads the clips and their order from the projection, never from a reference attribute", () => {
  const turn = (i, direction, message_index, part_index) =>
    clip(i, { direction, message_index, part_index });
  const first = turn(0, "input", 0, 0);
  const second = turn(1, "input", 2, 0);
  const third = turn(2, "input", 2, 1);
  const last = turn(3, "output", 0, 0);
  const prompt = clip(4, { purpose: "model_input" });
  const projected = [last, third, prompt, first, second];
  const carried = {
    "fi.attachment.schema_version": 1,
    "fi.attachment.refs": JSON.stringify(projected.map((x) => x.reference)),
  };
  for (const attributes of [{}, carried]) {
    const p = mapped(attributes, projected);
    expect(p.paths.size).toBe(0);
    expect(p.fallback).toEqual([first, second, third, last]);
    // Audio that is not a turn is left to the span's attachment list.
    expect(p.placed.has(prompt.reference.occurrence_id)).toBe(false);
    expect(p.placed.size).toBe(4);
  }
  // References alone name no clip the projection does not list.
  expect(mapped(carried, []).placed.size).toBe(0);
  expect(
    reservedClipValue(["fi.attachment.refs"], carried["fi.attachment.refs"]),
  ).toBe(true);
});

it("does not match assets, a different parent projection or whole-call audio", () => {
  const p = mapped(
    {
      a: `fi-attachment:${a.reference.attachment_id}`,
      b: uri(b),
      c: uri(call),
    },
    [a, call],
  );
  expect(p.paths.size).toBe(0);
  expect(p.fallback).toEqual([a]);
  expect(reservedClipValue(["audio"], "FI-attachment:not-a-ref")).toBe(true);
  expect(reservedClipValue(["audio"], "legacy.mp3")).toBe(false);
});

it("accepts exact ordinary projected audio only with an explicit attribute destination", () => {
  const other = clip(4, { purpose: "model_input" });
  expect(mapped({}, [other]).placed.size).toBe(0);
  expect(at(mapped({ voice: uri(other) }, [other]), "voice")).toEqual([other]);
});

// Several clips sharing one active slot, the way ClipControl wires them.
function Host({ items = [a, b] }) {
  const [active, setActive] = useState(null);
  return items.map((item, i) => (
    <InlineClipPlayer
      key={i}
      projectId={projectId}
      parent={parent}
      item={item}
      label={`Turn ${i}`}
      onActivate={setActive}
      active={active === item.reference.occurrence_id}
    />
  ));
}

beforeEach(() => {
  vi.spyOn(HTMLMediaElement.prototype, "load").mockImplementation(() => {});
  vi.spyOn(HTMLMediaElement.prototype, "pause").mockImplementation(() => {});
  // jsdom does not play media; report a play event so the UI sees playback.
  vi.spyOn(HTMLMediaElement.prototype, "play").mockImplementation(function () {
    fireEvent.play(this);
    return Promise.resolve();
  });
  resolveAttachments.mockImplementation(async (_, req) =>
    req.map((r) => readyGrant(r.occurrence_id)),
  );
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

it("keyboard activation grants only the selected clip, plays and releases the previous source", async () => {
  const { unmount } = render(<Host />);
  expect(resolveAttachments).not.toHaveBeenCalled();
  const user = userEvent.setup();
  const button = screen.getByRole("button", { name: "Play clip: Turn 0" });
  button.focus();
  await user.keyboard("{Enter}");
  const audio = screen.getByLabelText("Clip: Turn 0");
  await waitFor(() => expect(audio).toHaveAttribute("src"));
  expect(resolveAttachments.mock.calls[0].slice(0, 2)).toEqual([
    projectId,
    [
      {
        parent,
        occurrence_id: a.reference.occurrence_id,
        representation: "playable",
      },
    ],
  ]);
  fireEvent.loadedMetadata(audio);
  // The same button flips to Pause and keeps keyboard focus.
  expect(screen.getByRole("button", { name: "Pause clip: Turn 0" })).toBe(
    button,
  );
  expect(button).toHaveFocus();
  // Activating the next clip drops the first clip's source.
  await user.click(screen.getByRole("button", { name: "Play clip: Turn 1" }));
  expect(audio).not.toHaveAttribute("src");
  expect(resolveAttachments).toHaveBeenCalledTimes(2);
  unmount();
});

it("blocked autoplay keeps an enabled play button for the prepared source", async () => {
  HTMLMediaElement.prototype.play.mockRejectedValueOnce(Error());
  render(<Host />);
  const button = screen.getByRole("button", { name: "Play clip: Turn 0" });
  fireEvent.click(button);
  const audio = screen.getByLabelText("Clip: Turn 0");
  await waitFor(() => expect(audio).toHaveAttribute("src"));
  fireEvent.loadedMetadata(audio);
  await waitFor(() => expect(button).toHaveAccessibleName("Play clip: Turn 0"));
  // A direct click plays the source already prepared, without a new grant.
  fireEvent.click(button);
  expect(button).toHaveAccessibleName("Pause clip: Turn 0");
  expect(resolveAttachments).toHaveBeenCalledTimes(1);
});

it.each([
  ["pending", "Clip processing"],
  ["validating", "Clip processing"],
  ["partial", "Clip incomplete"],
  ["failed", "Clip unavailable"],
])("does not request %s bytes", (status, label) => {
  render(<Host items={[{ ...a, status }]} />);
  expect(screen.getByText(label)).toBeVisible();
  expect(resolveAttachments).not.toHaveBeenCalled();
});

it("a media error gets one fresh authorization; a second awaits explicit retry, denial stops playback", async () => {
  render(<Host />);
  fireEvent.click(screen.getByRole("button", { name: "Play clip: Turn 0" }));
  const el = screen.getByLabelText("Clip: Turn 0");
  await waitFor(() => expect(el).toHaveAttribute("src"));
  // First error: one automatic resolve on a fresh media session.
  fireEvent.error(el);
  await waitFor(() => expect(resolveAttachments).toHaveBeenCalledTimes(2));
  expect(resolveAttachments.mock.calls[1][3]?.fresh).toBe(true);
  await waitFor(() => expect(el).toHaveAttribute("src"));
  // Second error: the source is dropped and nothing is requested.
  fireEvent.error(el);
  await waitFor(() => expect(el).not.toHaveAttribute("src"));
  expect(resolveAttachments).toHaveBeenCalledTimes(2);
  // An explicit Retry that the resolver denies leaves the clip unavailable.
  resolveAttachments.mockResolvedValue([
    { occurrence_id: a.reference.occurrence_id, status: "expired" },
  ]);
  fireEvent.click(screen.getByRole("button", { name: "Retry clip: Turn 0" }));
  await screen.findByText("Clip unavailable");
  expect(el).not.toHaveAttribute("src");
  expect(resolveAttachments).toHaveBeenCalledTimes(3);
});
