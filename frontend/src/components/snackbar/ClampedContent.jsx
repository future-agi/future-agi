import React, { forwardRef, useState } from "react";
import PropTypes from "prop-types";
import {
  AUTH_REPLAY_MASK_CLASS,
  isMandatoryReplayBlockedPath,
} from "src/utils/sessionReplayPolicy";
import { StyledNotistack } from "./styles";
import ClampedMessage from "./ClampedMessage";

const ClampedContent = forwardRef(function ClampedContent(props, ref) {
  const { message, className, ...rest } = props;
  // Toasts render outside the page roots; on pages that session replay must
  // not show, mask their text too. Decided once, when the toast appears.
  const [maskInReplay] = useState(() =>
    isMandatoryReplayBlockedPath(globalThis.window?.location?.pathname),
  );
  return (
    <StyledNotistack
      ref={ref}
      {...rest}
      className={
        maskInReplay
          ? [className, AUTH_REPLAY_MASK_CLASS].filter(Boolean).join(" ")
          : className
      }
      message={
        React.isValidElement(message) ? (
          message
        ) : (
          <ClampedMessage>{message}</ClampedMessage>
        )
      }
    />
  );
});

ClampedContent.propTypes = {
  message: PropTypes.node,
  className: PropTypes.string,
};

export default ClampedContent;
