import { useRef } from "react";
import PropTypes from "prop-types";
import CustomDialog from "src/sections/develop-detail/Common/CustomDialog/CustomDialog";

/** A window that keeps what it said while it closes. The page forgets the plan or
 * add-on at once, and the window would name another one until it is gone. */
export default function PlanDialog(props) {
  const lastOpen = useRef(props);
  if (props.open) lastOpen.current = props;
  return (
    <CustomDialog
      {...lastOpen.current}
      open={props.open}
      // Its button can still be pressed then, after a no.
      onClickAction={props.open ? props.onClickAction : undefined}
    />
  );
}

PlanDialog.propTypes = {
  open: PropTypes.bool,
  onClickAction: PropTypes.func,
};
