import PropTypes from "prop-types";
import { Alert } from "@mui/material";
import { keysNotCheckedText } from "../panels/preflightCopy";

export default function KeysNotChecked({ names }) {
  return (
    <Alert severity="warning" data-testid="keys-not-checked">
      {keysNotCheckedText(names)}
    </Alert>
  );
}
KeysNotChecked.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
};
