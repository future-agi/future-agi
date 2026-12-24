import PropTypes from "prop-types";
import ErrorState from "src/components/error-state";

/**
 * Why a call cannot be compared with its baseline, in the server's words (no
 * session behind it, a call still running). Only a failure can be retried: a
 * refusal answers the same way every time.
 */
export default function CompareError({ error, onRetry, retrying = false }) {
  const refused = error?.statusCode >= 400 && error?.statusCode < 500;
  return (
    <ErrorState
      title="Couldn't compare with the baseline"
      detail={
        (refused && typeof error?.result === "string" && error.result) ||
        "Something went wrong while loading the comparison. Please try again."
      }
      onRetry={refused ? undefined : onRetry}
      retrying={retrying}
    />
  );
}

CompareError.propTypes = {
  error: PropTypes.shape({
    statusCode: PropTypes.number,
    result: PropTypes.oneOfType([PropTypes.string, PropTypes.object]),
  }),
  onRetry: PropTypes.func,
  retrying: PropTypes.bool,
};
