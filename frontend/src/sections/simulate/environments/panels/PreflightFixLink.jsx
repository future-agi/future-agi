import { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Link } from "@mui/material";
import { goToField } from "src/sections/common/agents/preflightChecks";

// Preflight text that takes the user to the first of `fields` on this form; plain text when the form has none.
export default function PreflightFixLink({ fields, children }) {
  const [field, setField] = useState(null);
  const key = (fields || []).join(" ");
  // Looked up after render: the fields mount in the same pass as this link.
  useEffect(() => {
    setField(
      key.split(" ").find((id) => id && document.getElementById(id)) || null,
    );
  }, [key]);
  if (!field) return children;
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
  fields: PropTypes.arrayOf(PropTypes.string),
  children: PropTypes.node,
};
