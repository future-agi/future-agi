// The short reason line for a failed Execute Custom Code cell. Callers render
// it as text (never as markup) and truncate it visually.

/** First non-empty line of `value_infos.reason` for an error cell, else "". */
export const codeCellReason = (cell) => {
  if (String(cell?.status ?? "").toLowerCase() !== "error") return "";
  let infos = cell?.value_infos ?? cell?.valueInfos;
  if (typeof infos === "string") {
    try {
      infos = JSON.parse(infos);
    } catch {
      return "";
    }
  }
  const reason = infos?.reason;
  if (typeof reason !== "string") return "";
  return (
    reason
      .split("\n")
      .map((line) => line.trim())
      .find(Boolean) ?? ""
  );
};
