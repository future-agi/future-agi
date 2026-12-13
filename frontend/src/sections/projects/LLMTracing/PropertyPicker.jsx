/* eslint-disable react-refresh/only-export-components */
/**
 * PropertyPicker — the trace filter property picker (search box, category
 * rail and property list). Import it from this module rather than from
 * TraceFilterPanel, which still holds the implementation.
 */
export {
  mergeRetainedAttributeProperties,
  PropertyPicker,
  PropertyPickerPaginationControl,
  shouldUseLegacyAttributeSearchFallback,
  shouldUseRetainedAttributePages,
} from "./TraceFilterPanel";
