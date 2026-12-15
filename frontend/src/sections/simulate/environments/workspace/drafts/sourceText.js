import { REVIEW_COPY as COPY } from "../workspace.constants";
import { sourceLine } from "./reviewView";

const clock = (iso) =>
  iso
    ? new Date(iso).toLocaleTimeString("en-US", {
        hour: "numeric",
        minute: "2-digit",
      })
    : "";

export const rowText = (row) =>
  Number.isInteger(row) ? COPY.fileRow(row) : null;

/** Where a change came from, in words: "From the builder chat · 2:53 PM". */
export const sourceText = (source) => {
  if (!source) return COPY.noSource;
  const line = sourceLine(source);
  const from = {
    chat: COPY.fromChat,
    file: COPY.fromFile(line.file),
    hand: COPY.byHand,
    update: COPY.fromUpdate,
  }[line.kind];
  return [from, rowText(line.row), clock(line.at)].filter(Boolean).join(" · ");
};
