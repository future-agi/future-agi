import React, { forwardRef, useEffect } from "react";
import PropTypes from "prop-types";

// A dialog transition that does not fade the surface. MUI's default Fade puts
// the whole dialog container at opacity 0 and ramps it up, so the page shows
// through the form while it opens. This one paints the dialog fully opaque on
// its first frame; only the backdrop (its own transition) fades.
const OpaqueDialogTransition = forwardRef(function OpaqueDialogTransition(
  {
    in: open,
    children,
    onEnter,
    onEntered,
    onExit,
    onExited,
    appear: _a,
    ...rest
  },
  ref,
) {
  useEffect(() => {
    const node = null;
    if (open) {
      onEnter?.(node, true);
      onEntered?.(node, true);
    } else {
      onExit?.(node);
      onExited?.(node);
    }
    // The callbacks are stable per open state in MUI's Modal.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
  return React.cloneElement(children, { ref, ...rest });
});

OpaqueDialogTransition.propTypes = {
  in: PropTypes.bool,
  appear: PropTypes.bool,
  children: PropTypes.element.isRequired,
  onEnter: PropTypes.func,
  onEntered: PropTypes.func,
  onExit: PropTypes.func,
  onExited: PropTypes.func,
};

export default OpaqueDialogTransition;
