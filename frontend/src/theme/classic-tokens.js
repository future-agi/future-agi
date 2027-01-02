// Pre-density design-system values (type roles and component sizes as they
// were before the app-wide 90% text / 80% spacing scale). Only <ClassicDensity>
// uses them: the projects list and loading states keep their current look.
// A frozen snapshot of ds-tokens.js; do not regenerate.

export const classicDsTypography = {
  fontFamily:
    'Inter, ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif',
  fontWeightRegular: 400,
  fontWeightMedium: 500,
  fontWeightSemiBold: 600,
  fontWeightBold: 600,
  h1: {
    fontSize: "1.5rem",
    lineHeight: "32px",
    fontWeight: 600,
    letterSpacing: "-0.01em",
  },
  h2: {
    fontSize: "1.25rem",
    lineHeight: "28px",
    fontWeight: 600,
    letterSpacing: "-0.01em",
  },
  h3: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
    fontWeight: 600,
  },
  h4: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
    fontWeight: 600,
  },
  h5: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  h6: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  subtitle1: {
    fontSize: "0.875rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  subtitle2: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  body1: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 400,
  },
  body2: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 400,
  },
  caption: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
    fontWeight: 400,
  },
  overline: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
    fontWeight: 500,
    letterSpacing: "0.04em",
    textTransform: "uppercase",
  },
  button: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
    textTransform: "none",
  },
  display: {
    fontSize: "2.0rem",
    lineHeight: "40px",
    fontWeight: 600,
    letterSpacing: "-0.02em",
  },
  title_lg: {
    fontSize: "1.5rem",
    lineHeight: "32px",
    fontWeight: 600,
    letterSpacing: "-0.01em",
  },
  title_md: {
    fontSize: "1.25rem",
    lineHeight: "28px",
    fontWeight: 600,
    letterSpacing: "-0.01em",
  },
  title_sm: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
    fontWeight: 600,
  },
  title_xs: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  body_md: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 400,
  },
  body_sm: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 400,
  },
  label_md: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 500,
  },
  label_sm: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
    fontWeight: 500,
  },
  code_sm: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
    fontWeight: 400,
    fontFamily:
      'ui-monospace, "SF Mono", SFMono-Regular, Menlo, "JetBrains Mono", monospace',
  },
  code_md: {
    fontSize: "0.75rem",
    lineHeight: "18px",
    fontWeight: 400,
    fontFamily:
      'ui-monospace, "SF Mono", SFMono-Regular, Menlo, "JetBrains Mono", monospace',
  },
  metric_lg: {
    fontSize: "1.5rem",
    lineHeight: "32px",
    fontWeight: 600,
    letterSpacing: "-0.01em",
  },
  metric_md: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
    fontWeight: 600,
  },
  s1: {
    fontSize: "0.75rem",
    lineHeight: "18px",
  },
  s1_2: {
    fontSize: "0.75rem",
    lineHeight: "18px",
  },
  s2: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
  },
  s2_1: {
    fontSize: "0.75rem",
    lineHeight: "18px",
  },
  s3: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
  },
  m1: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
  },
  m2: {
    fontSize: "0.9375rem",
    lineHeight: "22px",
  },
  m3: {
    fontSize: "0.75rem",
    lineHeight: "18px",
  },
  l1: {
    fontSize: "1.5rem",
    lineHeight: "32px",
  },
  l2: {
    fontSize: "1.5rem",
    lineHeight: "32px",
  },
  l3: {
    fontSize: "1.25rem",
    lineHeight: "28px",
  },
  subheader: {
    fontSize: "0.6875rem",
    lineHeight: "16px",
    fontWeight: 500,
    letterSpacing: "0.04em",
  },
};

export const classicDsSize = {
  control: {
    xs: 24,
    sm: 28,
    md: 32,
    lg: 36,
  },
  controlPaddingX: {
    xs: 8,
    sm: 10,
    md: 12,
    lg: 14,
  },
  icon: {
    xs: 12,
    sm: 14,
    md: 16,
    lg: 20,
  },
  row: {
    compact: 28,
    default: 36,
    twoLine: 48,
  },
  tableHeader: {
    compact: 28,
    default: 32,
  },
  badge: {
    sm: 18,
    md: 20,
  },
  avatar: {
    sm: 20,
    md: 24,
    lg: 32,
  },
  drawer: {
    sm: 480,
    md: 640,
    lg: 960,
  },
  dialog: {
    sm: 400,
    md: 560,
    lg: 720,
    xl: 960,
  },
  sidebar: {
    expanded: 200,
    collapsed: 52,
  },
};
