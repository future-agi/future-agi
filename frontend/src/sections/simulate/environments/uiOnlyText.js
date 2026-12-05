import { SHOW_UI_ONLY_FLOWS } from "./uiOnlyFeatures";

// Copy that says "UI only": the wording shows on a design-preview stack and
// customer builds get the plain line.
export const uiOnlyText = (flagged, plain) =>
  SHOW_UI_ONLY_FLOWS ? flagged : plain;
