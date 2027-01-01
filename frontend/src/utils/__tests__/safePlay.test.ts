import { describe, expect, it, vi } from "vitest";
import { safePlay } from "../safePlay";

const failingPlayer = (name: string) => {
  const error = Object.assign(new Error("Playback stopped"), { name });
  return { error, play: () => Promise.reject(error) };
};

describe("safePlay", () => {
  it("plays the player it is given", async () => {
    const play = vi.fn(() => Promise.resolve());
    await safePlay({ play });
    expect(play).toHaveBeenCalledTimes(1);
  });

  it("ignores a play that a pause cut short", async () => {
    await expect(
      safePlay(failingPlayer("AbortError")),
    ).resolves.toBeUndefined();
  });

  it("still fails on any other playback error", async () => {
    const player = failingPlayer("NotAllowedError");
    await expect(safePlay(player)).rejects.toBe(player.error);
  });

  it.each([null, undefined, {}])("does nothing for %s", async (player) => {
    await expect(safePlay(player)).resolves.toBeUndefined();
  });
});
