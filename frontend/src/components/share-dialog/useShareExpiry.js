import { useCallback, useMemo, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { useUpdateSharedLink } from "src/api/shared-links";
import { useGenerationReset } from "./useDialogGeneration";

const DAY_MS = 24 * 60 * 60 * 1000;

export const EXPIRY_PRESETS = [
  { value: "never", label: "Never", days: null },
  { value: "1d", label: "24 hours", days: 1 },
  { value: "7d", label: "7 days", days: 7 },
  { value: "30d", label: "30 days", days: 30 },
  { value: "90d", label: "90 days", days: 90 },
];

export function formatExpiryLabel(expiresAt) {
  if (!expiresAt) return "Never expires";
  const parsed = Date.parse(expiresAt);
  if (Number.isNaN(parsed)) return "Expires (unrecognized date)";
  const formatted = new Intl.DateTimeFormat("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  }).format(new Date(parsed));
  return `Expires ${formatted}`;
}

export function computePresetExpiresAt(presetValue, nowMs = Date.now()) {
  const preset = EXPIRY_PRESETS.find((item) => item.value === presetValue);
  if (!preset || preset.days === null) return null;
  return new Date(nowMs + preset.days * DAY_MS).toISOString();
}

// Link expiration state. Only server-confirmed expires_at values are treated
// as settled; a failed update rereads rather than assuming rollback.
export default function useShareExpiry({
  shareLink,
  linksUpdatedAt,
  linkBlocked,
  refetch,
  generation,
}) {
  const [pending, setPending] = useState(false);
  const [ackExpiry, setAckExpiry] = useState(null); // { linkId, expiresAt, preset, at }
  const [expiryUnknown, setExpiryUnknown] = useState(false);
  const [expiryNotice, setExpiryNotice] = useState(null);
  const updateMutation = useUpdateSharedLink();

  useGenerationReset(generation, () => {
    setPending(false);
    setAckExpiry(null);
    setExpiryUnknown(false);
    setExpiryNotice(null);
    updateMutation.reset?.();
  });

  const serverExpiresAt = shareLink?.expires_at ?? null;
  const activeAck = useMemo(() => {
    if (ackExpiry && shareLink?.id && ackExpiry.linkId === shareLink.id) {
      const serverIsNewer =
        typeof linksUpdatedAt === "number" && linksUpdatedAt > ackExpiry.at;
      if (!serverIsNewer) return ackExpiry;
    }
    return null;
  }, [ackExpiry, shareLink, linksUpdatedAt]);

  const confirmedExpiresAt = activeAck ? activeAck.expiresAt : serverExpiresAt;
  const selectedValue = !confirmedExpiresAt
    ? "never"
    : activeAck?.preset || "custom";

  const settling = expiryUnknown || pending;
  const ready = Boolean(shareLink?.id) && !linkBlocked && !settling;

  const clearUnknown = useCallback(() => {
    setExpiryUnknown(false);
    setExpiryNotice(null);
  }, []);

  const changeExpiry = useCallback(
    (presetValue) => {
      if (!ready || presetValue === "custom") return;
      if (presetValue === "never" && !confirmedExpiresAt) return;
      const linkId = shareLink.id;
      const gen = generation.current;
      const nextExpiresAt = computePresetExpiresAt(presetValue);
      setPending(true);
      setExpiryNotice(null);
      updateMutation.mutate(
        { id: linkId, expires_at: nextExpiresAt },
        {
          onSuccess: (response) => {
            if (gen !== generation.current) return;
            const result = response?.data?.result;
            const confirmed =
              result && Object.hasOwn(result, "expires_at")
                ? result.expires_at
                : nextExpiresAt;
            setAckExpiry({
              linkId,
              expiresAt: confirmed,
              preset: confirmed ? presetValue : "never",
              at: Date.now(),
            });
            setPending(false);
            setExpiryUnknown(false);
          },
          onError: async () => {
            if (gen !== generation.current) return;
            setPending(false);
            setExpiryUnknown(true);
            setExpiryNotice(
              "Could not confirm the expiration change. Rechecking the current setting…",
            );
            const result = await refetch();
            if (gen !== generation.current) return;
            if (result) {
              setAckExpiry(null);
              setExpiryUnknown(false);
              setExpiryNotice(null);
              enqueueSnackbar(
                "Couldn't confirm the expiration change. Showing the current setting.",
                { variant: "warning" },
              );
            } else {
              setExpiryNotice(
                "The expiration setting couldn't be confirmed. Recheck to continue.",
              );
            }
          },
        },
      );
    },
    [ready, confirmedExpiresAt, shareLink, updateMutation, refetch, generation],
  );

  return {
    confirmedExpiresAt,
    selectedValue,
    pending,
    expiryUnknown,
    settling,
    ready,
    notice:
      expiryUnknown && !pending && expiryNotice
        ? { message: expiryNotice, action: "Recheck" }
        : null,
    changeExpiry,
    clearUnknown,
  };
}
