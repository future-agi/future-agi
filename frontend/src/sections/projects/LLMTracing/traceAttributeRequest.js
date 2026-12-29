import { ATTRIBUTE_KEY_BUDGET } from "src/api/contracts/filter-contract";
import { NON_ATTRIBUTE_CUSTOM_COLUMN_IDS } from "./defaultColumns";

// The Skills column (SKILL-TRACES §7.1) is hydrated per page from the
// trace-skills read, never as a latest-value attribute key: that path keeps
// one value per key per trace and cannot show every skill a trace loaded.
const NON_ATTRIBUTE_IDS = new Set(NON_ATTRIBUTE_CUSTOM_COLUMN_IDS);

export const getRequestedTraceAttributeKeys = (columns = []) =>
  Array.from(
    new Set(
      (columns || [])
        .filter(
          (column) =>
            column?.groupBy === "Custom Columns" && column?.isVisible !== false,
        )
        .map((column) => column?.id)
        .filter((id) => Boolean(id) && !NON_ATTRIBUTE_IDS.has(id)),
    ),
  );

export const getTraceAttributeRequestKey = (columns = []) =>
  JSON.stringify(getRequestedTraceAttributeKeys(columns));

export const getTraceAttributeRequestParamsFromKey = (key) =>
  key === "[]" ? {} : { attribute_keys: key };

export const getTraceAttributeRequestParams = (columns = []) =>
  getTraceAttributeRequestParamsFromKey(getTraceAttributeRequestKey(columns));

export const ATTRIBUTE_KEY_BUDGET_MESSAGE =
  "Too many custom attribute columns are selected for this view. Remove some custom columns and try again.";

export const isAttributeKeyBudgetError = (error) => {
  const status = error?.response?.status ?? error?.statusCode;
  const code = error?.response?.data?.code ?? error?.code;
  return status === 400 && code === ATTRIBUTE_KEY_BUDGET.overBudgetCode;
};
