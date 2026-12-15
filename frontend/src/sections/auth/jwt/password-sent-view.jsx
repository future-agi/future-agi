import PropTypes from "prop-types";
import React from "react";
import PasswordSentLogin from "./PasswordSentView.jsx/PasswordSentLogin";

const PasswordSentView = ({
  email,
  emailLabel,
  setRegisterSuccess,
  isSubmitting,
  errorMsg,
}) => {
  return (
    <PasswordSentLogin
      email={email}
      emailLabel={emailLabel}
      setRegisterSuccess={setRegisterSuccess}
      errorMsg={errorMsg}
      isSubmitting={isSubmitting}
    />
  );
};

export default PasswordSentView;

PasswordSentView.propTypes = {
  email: PropTypes.string,
  emailLabel: PropTypes.string,
  setRegisterSuccess: PropTypes.func,
  isSubmitting: PropTypes.bool,
  errorMsg: PropTypes.string,
};
