import PropTypes from "prop-types";
import React from "react";
import PasswordSentLogin from "./PasswordSentView.jsx/PasswordSentLogin";

const PasswordSentView = ({
  email,
  setRegisterSuccess,
  isSubmitting,
  errorMsg,
}) => {
  return (
    <PasswordSentLogin
      email={email}
      setRegisterSuccess={setRegisterSuccess}
      errorMsg={errorMsg}
      isSubmitting={isSubmitting}
    />
  );
};

export default PasswordSentView;

PasswordSentView.propTypes = {
  email: PropTypes.string,
  setRegisterSuccess: PropTypes.func,
  isSubmitting: PropTypes.bool,
  errorMsg: PropTypes.string,
  password: PropTypes.object,
};
