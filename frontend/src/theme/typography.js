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

// Type comes from the Future AGI Design System (ds-tokens.js): 12px UI default,
// 12px body, 11px smallest text (and the uppercase overline, `subheader`), weights 400/500/600 — fontWeightBold is 600, so
// anything asking for bold renders semibold. The legacy custom variants below
// are snapped onto the same scale so existing screens keep their meaning.
// Legacy custom variants: [fontSize px, lineHeight] per density. "compact" is
// the app-wide 90% scale; "classic" is the pre-density size that
// <ClassicDensity> (projects list, loading states) keeps.
const LEGACY_SIZES = {
  compact: {
    subheader: [10, "14px"],
    s1: [11, "16px"],
    s1_2: [11, "16px"],
    s2: [10, "14px"],
    s2_1: [11, "16px"],
    s3: [10, "14px"],
    m1: [14, "20px"],
    m2: [14, "20px"],
    m3: [11, "16px"],
    l1: [22, "29px"],
    l2: [22, "29px"],
    l3: [18, "25px"],
  },
  classic: {
    subheader: [11, "16px"],
    s1: [12, "18px"],
    s1_2: [12, "18px"],
    s2: [11, "16px"],
    s2_1: [12, "18px"],
    s3: [11, "16px"],
    m1: [15, "22px"],
    m2: [15, "22px"],
    m3: [12, "18px"],
    l1: [24, "32px"],
    l2: [24, "32px"],
    l3: [20, "28px"],
  },
};

export function makeTypography(type = dsTypography, density = "compact") {
  const legacy = LEGACY_SIZES[density];
  const at = (name) => ({
    fontSize: pxToRem(legacy[name][0]),
    lineHeight: legacy[name][1],
  });
  return {
    ...type,
    // Typed so `tsc --noEmit` accepts the generated string values as MUI's
    // TextTransform union (the project type-checks its JS).
    overline: {
      ...type.overline,
      textTransform: /** @type {"uppercase"} */ (type.overline.textTransform),
    },
    button: {
      ...type.button,
      textTransform: /** @type {"none"} */ (type.button.textTransform),
    },
    fontFamily: primaryFont,
    fontSecondaryFamily: secondaryFont,
    subheader: {
      ...at("subheader"),
      fontWeight: 500,
      letterSpacing: "0.04em",
    },
    // Text a person reads through, such as a conversation: a message at 14px
    // and what stands beside it at 12px. The same in both densities.
    reading: { fontSize: pxToRem(14), lineHeight: "22px", fontWeight: 400 },
    reading_side: {
      fontSize: pxToRem(12),
      lineHeight: "18px",
      fontWeight: 400,
    },
    // Interface and body text are both 12px; nothing uses 13px.
    s1: at("s1"),
    s1_2: at("s1_2"),
    s2: at("s2"),
    s2_1: at("s2_1"),
    s3: at("s3"),
    // Page titles: compact, like Linear and PostHog.
    m1: at("m1"),
    m2: at("m2"),
    // m2 is only for drawer/dialog titles; m3 was used for body and card
    // text, so it is the section/body size.
    m3: at("m3"),
    l1: at("l1"),
    l2: at("l2"),
    l3: at("l3"),
  };
}

export const typography = makeTypography();
