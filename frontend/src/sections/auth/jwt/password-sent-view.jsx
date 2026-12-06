import { Stack } from "@mui/material";
import PropTypes from "prop-types";
import React from "react";
import PasswordSentLogin from "./PasswordSentView.jsx/PasswordSentLogin";

const PasswordSentView = ({ email, setRegisterSuccess }) => {
  return (
    <Stack spacing={2} sx={{ mb: 3, alignItems: "center", minHeight: 350 }}>
      <PasswordSentLogin
        email={email}
        setRegisterSuccess={setRegisterSuccess}
      />
    </Stack>
  );
};

export default PasswordSentView;

PasswordSentView.propTypes = {
  email: PropTypes.string,
  setRegisterSuccess: PropTypes.func,
};
