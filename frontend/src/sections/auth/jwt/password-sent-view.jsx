import PropTypes from "prop-types";
import React from "react";
import PasswordSentLogin from "./PasswordSentView.jsx/PasswordSentLogin";

const PasswordSentView = ({ email, emailLabel, setRegisterSuccess }) => {
  return (
    <PasswordSentLogin
      email={email}
      emailLabel={emailLabel}
      setRegisterSuccess={setRegisterSuccess}
    />
  );
};

PasswordSentView.propTypes = {
  email: PropTypes.string,
  emailLabel: PropTypes.string,
  setRegisterSuccess: PropTypes.func,
};

export default PasswordSentView;
