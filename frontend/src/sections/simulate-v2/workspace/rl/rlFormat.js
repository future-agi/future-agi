/* Small text helpers for the RL access tab. Components live in .jsx files. */
import { envLabelOf } from "../../_mock/envVersionKinds";

export const pctText = (rate) =>
  rate == null ? "—" : `${Math.round(rate * 100)}%`;

/* "+13 pts" / "−4 pts" / "0 pts"; null when there's nothing to compare. */
export const ptsText = (delta) => {
  if (delta == null) return null;
  if (delta === 0) return "0 pts";
  return `${delta > 0 ? "+" : "−"}${Math.abs(delta)} pts`;
};

export const deltaColor = (delta) =>
  delta == null || delta === 0
    ? "text.tertiary"
    : delta > 0
      ? "status.success.fg"
      : "status.danger.fg";

export const dateText = (iso) =>
  new Date(iso).toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
  });

export const dateTimeText = (iso) =>
  `${dateText(iso)} · ${new Date(iso).toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  })}`;

export const plural = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;

/* Table cell styles shared by the tab's tables (DS: 36px rows, hairlines). */
export const NUM_SX = {
  typography: "s3",
  textAlign: "right",
  fontVariantNumeric: "tabular-nums",
  whiteSpace: "nowrap",
};
export const TABLE_SX = {
  "& thead th": { whiteSpace: "nowrap" },
  "& tbody tr": { height: 36 },
  "& tbody td": { py: 0 },
};
export const CELL_SX = { typography: "s2", color: "text.secondary" };

/* "Earlier locks · v2 3 Nov – 9 Nov, v1 …" — the locks that were unlocked, newest first; null for none. */
export const earlierLocksText = (env, envState) => {
  const list = envState?.rlLockHistory || [];
  if (!list.length) return null;
  return `Earlier locks · ${list
    .map(
      (l) =>
        `${envLabelOf(env, envState, l.version)} ${dateText(l.at)} – ${dateText(l.unlockedAt)}`,
    )
    .join(", ")}`;
};

/* One calm flash on a row a link pointed at (sx accepts this function). */
export const flashSx = (theme) => ({
  "@keyframes rl-row-flash": {
    "0%, 50%": { backgroundColor: theme.palette.action.selected },
    "100%": { backgroundColor: "transparent" },
  },
  animation: "rl-row-flash 2.4s ease-out 1",
});
