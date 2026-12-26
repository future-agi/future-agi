import PropTypes from "prop-types";
import { Alert, Button, Collapse } from "@mui/material";

// "Select all matching filter" opt-in banner. Appears above the
// grid when the user ticks the header "Select all" checkbox and the grid
// enters ag-grid's inverted-selection mode. Clicking the link hides the
// banner and flips the parent into filter-mode selection, which lets bulk
// actions target the full filtered set server-side via the Phase 2
// annotation-queue `selection` payload.
// `everyPageSelected`: the header checkbox already selected every matching
// row, so the banner says that and has nothing left to offer.
export default function SelectAllBanner({
  visible,
  everyPageSelected = false,
  visibleCount,
  pageRowCount,
  hasMore = false,
  totalMatching,
  totalMatchingIsLowerBound = false,
  noun = "trace",
  onSelectAll,
}) {
  const pluralize = (n, base) => (n === 1 ? base : `${base}s`);
  const effectivePageRowCount = pageRowCount ?? visibleCount;
  const allMatchingAlreadyOnPage =
    !hasMore &&
    !totalMatchingIsLowerBound &&
    effectivePageRowCount > 0 &&
    totalMatching > 0 &&
    effectivePageRowCount >= totalMatching;
  const shouldShow = Boolean(visible && !allMatchingAlreadyOnPage);
  return (
    <Collapse in={shouldShow} unmountOnExit>
      <Alert
        severity="info"
        role="status"
        icon={false}
        action={
          everyPageSelected ? undefined : (
            <Button
              size="small"
              variant="text"
              color="primary"
              onClick={onSelectAll}
            >
              {totalMatchingIsLowerBound
                ? `Select all matching ${pluralize(2, noun)} (≥${totalMatching.toLocaleString()})`
                : `Select all ${totalMatching.toLocaleString()} ${pluralize(totalMatching, noun)} matching your filter`}
            </Button>
          )
        }
      >
        {everyPageSelected
          ? `All matching ${pluralize(2, noun)} are selected, on every page, except rows you untick.`
          : `${visibleCount} ${pluralize(visibleCount, noun)} on this page selected.`}
      </Alert>
    </Collapse>
  );
}

SelectAllBanner.propTypes = {
  visible: PropTypes.bool.isRequired,
  everyPageSelected: PropTypes.bool,
  visibleCount: PropTypes.number.isRequired,
  pageRowCount: PropTypes.number,
  hasMore: PropTypes.bool,
  totalMatching: PropTypes.number.isRequired,
  totalMatchingIsLowerBound: PropTypes.bool,
  noun: PropTypes.string,
  onSelectAll: PropTypes.func.isRequired,
};
