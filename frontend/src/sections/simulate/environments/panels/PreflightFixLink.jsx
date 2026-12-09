import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Link } from "@mui/material";
import { goToField } from "./preflightChecks";

// Preflight text that takes the user to the field that fixes it; plain text when this form has no such field.
export default function PreflightFixLink({ field, children }) {
  const [onForm, setOnForm] = useState(false);
  // Looked up after render: the field mounts in the same pass as this link.
  useEffect(() => {
    setOnForm(!!field && !!document.getElementById(field));
  }, [field]);
  if (!onForm) return children;
  return (
    <Link
      component="button"
      type="button"
      color="inherit"
      underline="always"
      onClick={() => goToField(field)}
      sx={{ font: "inherit", textAlign: "left", verticalAlign: "baseline" }}
    >
      {children}
    </Link>
  );
}

PreflightFixLink.propTypes = {
  field: PropTypes.string,
  children: PropTypes.node,
};
