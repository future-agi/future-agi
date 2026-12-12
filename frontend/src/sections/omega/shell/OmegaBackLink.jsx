import React from "react";
import PropTypes from "prop-types";
import Link from "@mui/material/Link";

import { RouterLink } from "src/routes/components";

// The back path every Omega page frame shows above its title (DECISIONS-1122
// D3): a single grey 13px "← <Parent>" link, no breadcrumb trail, no icon.
export default function OmegaBackLink({ href, label }) {
  return (
    <Link
      component={RouterLink}
      href={href}
      underline="none"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        alignSelf: "flex-start",
        fontSize: 13,
        lineHeight: "20px",
        fontWeight: 400,
        color: "text.secondary",
        "&:hover": { color: "text.primary" },
      }}
    >
      <span aria-hidden>←</span>
      {label}
    </Link>
  );
}

OmegaBackLink.propTypes = {
  href: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
};
