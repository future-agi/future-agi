export const LIVEKIT_URL_ERROR =
  "LiveKit URL must start with wss:// or https:// (for example, wss://your-project.livekit.cloud).";

export function livekitUrlErrorOf(raw) {
  const value = String(raw || "").trim();
  if (!value) return null;
  try {
    const parsed = new URL(value);
    if (
      (parsed.protocol !== "wss:" && parsed.protocol !== "https:") ||
      !parsed.hostname ||
      parsed.username ||
      parsed.password
    ) {
      return LIVEKIT_URL_ERROR;
    }
    return null;
  } catch {
    return LIVEKIT_URL_ERROR;
  }
}
