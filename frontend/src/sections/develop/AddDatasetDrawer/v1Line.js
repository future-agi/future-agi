// W3-7: every create door's last line, one wording.
import { fmtCount } from "src/sections/common/format/fmt";
import { versionedGridWritesOn } from "src/sections/develop-detail/DataTab/dataAccessGate";

/**
 * `Creates "Refund review" at v1 · 1 row · 2 columns · note: Started blank · 2 columns`.
 * Where edits are saved at once no version is made, so the line names neither
 * v1 nor its note.
 */
export const v1LineText = (v1) => {
  if (!v1) return "";
  const size = `${fmtCount(v1.rows, "row")} · ${fmtCount(v1.columns, "column")}`;
  return versionedGridWritesOn()
    ? `Creates "${v1.name}" at v1 · ${size} · note: ${v1.note}`
    : `Creates "${v1.name}" · ${size}`;
};
