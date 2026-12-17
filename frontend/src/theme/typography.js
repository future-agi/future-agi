import { dsTypography } from "./ds-tokens";

// ----------------------------------------------------------------------

export function remToPx(value) {
  return Math.round(parseFloat(value) * 16);
}

export function pxToRem(value) {
  return `${value / 16}rem`;
}

export function responsiveFontSizes({ sm, md, lg }) {
  return {
    "@media (min-width:600px)": {
      fontSize: pxToRem(sm),
    },
    "@media (min-width:900px)": {
      fontSize: pxToRem(md),
    },
    "@media (min-width:1200px)": {
      fontSize: pxToRem(lg),
    },
  };
}

export const primaryFont =
  'Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif';
export const secondaryFont = "Inter, sans-serif";

// ----------------------------------------------------------------------

// Type comes from the Future AGI Design System (ds-tokens.js): 10px UI default,
// 10px body, 9px smallest text (and the uppercase overline, `subheader`), weights 400/500/600 — fontWeightBold is 600, so
// anything asking for bold renders semibold. The legacy custom variants below
// are snapped onto the same scale so existing screens keep their meaning.
export const typography = {
  ...dsTypography,
  // Typed so `tsc --noEmit` accepts the generated string values as MUI's
  // TextTransform union (the project type-checks its JS).
  overline: {
    ...dsTypography.overline,
    textTransform: /** @type {"uppercase"} */ (
      dsTypography.overline.textTransform
    ),
  },
  button: {
    ...dsTypography.button,
    textTransform: /** @type {"none"} */ (dsTypography.button.textTransform),
  },
  fontFamily: primaryFont,
  fontSecondaryFamily: secondaryFont,
  subheader: {
    fontSize: pxToRem(9),
    lineHeight: "14px",
    fontWeight: 500,
    letterSpacing: "0.04em",
  },
  // Interface and reading text are both 10px.
  s1: { fontSize: pxToRem(10), lineHeight: "15px" },
  s1_2: { fontSize: pxToRem(10), lineHeight: "15px" },
  s2: { fontSize: pxToRem(9), lineHeight: "14px" },
  s2_1: { fontSize: pxToRem(10), lineHeight: "15px" },
  s3: { fontSize: pxToRem(9), lineHeight: "14px" },
  // Page titles: compact, like Linear and PostHog.
  m1: { fontSize: pxToRem(13), lineHeight: "19px" },
  m2: { fontSize: pxToRem(13), lineHeight: "19px" },
  // 13px is only for drawer/dialog titles (m2); m3 was used for body and
  // card text, so it is the 10px section/body size.
  m3: { fontSize: pxToRem(10), lineHeight: "15px" },
  l1: { fontSize: pxToRem(20), lineHeight: "27px" },
  l2: { fontSize: pxToRem(20), lineHeight: "27px" },
  l3: { fontSize: pxToRem(17), lineHeight: "24px" },
};
