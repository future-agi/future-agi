type Playable = { play?: () => unknown } | null | undefined;

const isInterruptedPlay = (error: unknown) =>
  (error as { name?: unknown } | null)?.name === "AbortError";

export async function safePlay(player: Playable): Promise<void> {
  try {
    await player?.play?.();
  } catch (error) {
    if (!isInterruptedPlay(error)) throw error;
  }
}
