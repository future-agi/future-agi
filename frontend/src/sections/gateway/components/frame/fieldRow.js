// A small labelled field carries its label above the box: 16px of label and
// 6px of gap, then a 28px box. In a row of fields and actions, a button,
// chip or icon centred on the whole control sits high next to the box.
// These line them up with the box itself.
export const FIELD_LABEL_OFFSET = "22px";
export const FIELD_HEIGHT = "28px";

// For a row with alignItems="center" whose fields have no helper text:
// every child that is not a field drops by the label's height, so its
// centre meets the box's centre whatever its own height. Mark a child
// that should stay put (a nested group with its own fields) with
// className={FIELD_ROW_KEEP}.
export const FIELD_ROW_KEEP = "field-row-keep";
export const fieldRowSx = {
  [`& > :not(.MuiFormControl-root):not(.${FIELD_ROW_KEEP})`]: {
    mt: FIELD_LABEL_OFFSET,
    flexShrink: 0,
  },
};

// For a row with alignItems="flex-start" (fields with helper text or
// errors below them): wrap each action in a Box with this sx, so it sits
// in a band level with the box.
export const atFieldSx = {
  mt: FIELD_LABEL_OFFSET,
  minHeight: FIELD_HEIGHT,
  display: "flex",
  alignItems: "center",
  flexShrink: 0,
};

// Every field in a gateway drawer or dialog is the gateway's 28px box
// (FIELD_HEIGHT), not the DS small field, which is 32px. A small multi-value
// picker (Autocomplete) pads itself to 36px; this brings it to 28 like the
// text fields and selects beside it. Spread into the drawer or dialog paper's sx; the
// extra .MuiAutocomplete-root outranks MUI's own small-size padding rule.
export const smallFieldSx = {
  "& .MuiAutocomplete-root .MuiAutocomplete-inputRoot.MuiInputBase-sizeSmall": {
    py: "2px",
  },
};

// Gateway drawers keep the page behind them visible, like the environments
// drawer: no dimming backdrop. Spread into a Drawer's ModalProps.
export const transparentBackdropModalProps = {
  BackdropProps: { style: { backgroundColor: "transparent" } },
};
