import { seriesColor } from "src/theme/data-colors";

// Shared step-kind color map across DivergenceRibbon, RibbonKey, and CardsView.
// Categories map into the DS data palette (`theme.palette.data`); outcomes use
// DS status tokens so light and dark themes stay consistent everywhere.
const KIND_DATA_INDEX = {
  retrieval: 0,
  reply: 1,
  tool: 2,
  file_edit: 3,
  command: 3,
  test: 3,
  subagent: 3,
  customer: 7,
};

export function stepKindColor(theme, kind) {
  const hasData =
    Array.isArray(theme?.palette?.data) && theme.palette.data.length > 0;
  if (kind in KIND_DATA_INDEX) {
    if (hasData) return seriesColor(theme, KIND_DATA_INDEX[kind]);
    if (kind === "reply") return theme.palette.info.main;
    if (kind === "retrieval") return theme.palette.primary.main;
    if (kind === "tool") return theme.palette.success.main;
    if (kind === "customer") return theme.palette.text.disabled;
    return theme.palette.warning.main;
  }
  if (kind === "end") {
    return theme.palette.status?.neutral?.solid ?? theme.palette.text.secondary;
  }
  // `think` and any unknown step kind share a subtle neutral fallback.
  return theme.palette.border?.strong ?? theme.palette.divider;
}

export function stepErrorColor(theme) {
  return theme.palette.status?.danger?.fg ?? theme.palette.error.main;
}

export function stepDiffColor(theme) {
  return theme.palette.status?.discovery?.fg ?? theme.palette.primary.main;
}
