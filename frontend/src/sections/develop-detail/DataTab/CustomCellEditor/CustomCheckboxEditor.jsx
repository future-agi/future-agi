import { Box, Checkbox } from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect } from "react";

const CustomCheckboxEditor = (props) => {
  const { value, onValueChange } = props;
  const handleChange = (event) => {
    event.stopPropagation();
    event.preventDefault();
    onValueChange(event.target.checked);
    props.stopEditing();
  };

  useEffect(() => {
    const handleEscape = (e) => {
      if (e.key === "Escape") {
        props.stopEditing();
      }
    };
    window.addEventListener("keydown", handleEscape);
    return () => {
      window.removeEventListener("keydown", handleEscape);
    };
  }, [props]);
  const normalized =
    typeof value === "string" ? value.trim().toLowerCase() : value;
  const isChecked =
    normalized === true ||
    normalized === "true" ||
    normalized === "passed" ||
    normalized === "yes" ||
    normalized === "1";
  return (
    <Box
      sx={{
        height: "100%",
        lineHeight: "1.5",
        display: "flex",
        justifyContent: "center",
      }}
    >
      <Box>
        <Checkbox checked={isChecked} onChange={handleChange} />
      </Box>
    </Box>
  );
};

CustomCheckboxEditor.propTypes = {
  value: PropTypes.oneOfType([PropTypes.bool, PropTypes.string]),
  onValueChange: PropTypes.func,
  stopEditing: PropTypes.func,
};

export default CustomCheckboxEditor;
