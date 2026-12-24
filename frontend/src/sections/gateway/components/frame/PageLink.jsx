import React from "react";
import PropTypes from "prop-types";
import { Link } from "@mui/material";
import Iconify from "src/components/iconify";
import { RouterLink } from "src/routes/components";

// A link to another page or doc, not an action: text with an arrow,
// underlined on hover. Actions are buttons (outlined, or the one filled
// primary); this is only for "go somewhere". `to` is an in-app route,
// `href` an outside page (opens in a new tab), `onClick` a handler that
// navigates.
const PageLink = React.forwardRef(function PageLink(
  { to, href, onClick, children, sx, color = "text.link", ...rest },
  ref,
) {
  const external = Boolean(href) && !to;
  const linkProps = to
    ? { component: RouterLink, href: to }
    : href
      ? { href, target: "_blank", rel: "noopener noreferrer" }
      : { component: "button", type: "button", onClick };
  return (
    <Link
      ref={ref}
      {...linkProps}
      {...(to || href ? { onClick } : {})}
      underline="hover"
      color={color}
      typography="s1"
      sx={{
        display: "inline-flex",
        alignItems: "center",
        gap: 0.5,
        fontWeight: "fontWeightMedium",
        whiteSpace: "nowrap",
        border: 0,
        p: 0,
        bgcolor: "transparent",
        cursor: "pointer",
        ...sx,
      }}
      {...rest}
    >
      {children}
      <Iconify
        icon={
          external ? "solar:arrow-right-up-linear" : "solar:arrow-right-linear"
        }
        width={14}
        aria-hidden
      />
    </Link>
  );
});

PageLink.propTypes = {
  to: PropTypes.string,
  href: PropTypes.string,
  onClick: PropTypes.func,
  children: PropTypes.node,
  sx: PropTypes.object,
  color: PropTypes.string,
};

export default PageLink;
