import PropTypes from "prop-types";
import { TextField } from "@mui/material";
import {
  AUTH_REPLAY_MASK_CLASS,
  REPLAY_BLOCK_CLASS,
} from "src/utils/sessionReplayPolicy";

const REPLAY_PROTECTED_CLASSES = `${AUTH_REPLAY_MASK_CLASS} ${REPLAY_BLOCK_CLASS}`;

const mergeClasses = (...classes) =>
  classes
    .flatMap((value) => (typeof value === "string" ? value.split(/\s+/) : []))
    .filter(Boolean)
    .filter((name, index, list) => list.indexOf(name) === index)
    .join(" ");

export default function OneTimeSecretField({
  className,
  InputProps = {},
  inputProps = {},
  ...rest
}) {
  const { className: inputRootClassName, ...restInputProps } = InputProps;
  const { className: nativeInputClassName, ...restNativeInputProps } =
    inputProps;

  return (
    <TextField
      {...rest}
      className={mergeClasses(REPLAY_PROTECTED_CLASSES, className)}
      InputProps={{
        readOnly: true,
        ...restInputProps,
        className: mergeClasses(REPLAY_PROTECTED_CLASSES, inputRootClassName),
      }}
      inputProps={{
        "data-sentry-block": "",
        ...restNativeInputProps,
        className: mergeClasses(REPLAY_PROTECTED_CLASSES, nativeInputClassName),
      }}
    />
  );
}

OneTimeSecretField.propTypes = {
  className: PropTypes.string,
  InputProps: PropTypes.object,
  inputProps: PropTypes.object,
};
