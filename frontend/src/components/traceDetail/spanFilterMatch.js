// TODO: operator meaning is a copy of the backend span filter builders; move
// span filtering to the trace-detail API so there is one owner.

import {
  NO_VALUE_FILTER_OPS,
  RANGE_FILTER_OPS,
} from "src/api/contracts/filter-contract.generated";
import {
  isNativeColumnType,
  normalizeColumnType,
} from "src/api/contracts/filter-contract";
import { normalizeFieldType } from "src/sections/projects/LLMTracing/normalizeFieldType";

const NO_VALUE_OP_SET = new Set(NO_VALUE_FILTER_OPS);
const RANGE_OP_SET = new Set(RANGE_FILTER_OPS);

const SPAN_FIELD = {
  // static panel ids
  span_name: "name",
  name: "name",
  node_type: "observation_type",
  span_id: "id",
  trace_id: "trace",
  tag: "tags",
  status: "status",
  model: "model",
  provider: "provider",
  cost: "cost",
  // legacy dashboard catalog ids
  latency: "latency_ms",
  tokens: "total_tokens",
  input_tokens: "prompt_tokens",
  output_tokens: "completion_tokens",
  // native property catalog ids for source "spans"
  latency_ms: "latency_ms",
  total_tokens: "total_tokens",
  prompt_tokens: "prompt_tokens",
  completion_tokens: "completion_tokens",
  // legacy saved-view ids
  traceName: "name",
  nodeType: "observation_type",
};

const NEGATED_OP = {
  not_in: "in",
  is_not: "is",
  not_equals: "equals",
  not_contains: "contains",
  not_between: "between",
};

const isPresentScalar = (v) => v !== "" && v !== null && v !== undefined;

export function resolveSpanField(filter) {
  if (!filter?.field) return null;
  if (String(filter.fieldType || "").toLowerCase() === "annotator") {
    return null;
  }
  const fieldType = normalizeFieldType(filter.fieldType, filter.attributeTypes);
  if (fieldType === "map" || fieldType === "date") {
    return null;
  }
  const colType = normalizeColumnType(
    filter.apiColType || filter.fieldCategory,
  );
  if (colType === "SPAN_ATTRIBUTE") {
    const key = filter.field;
    return (span) => span?.span_attributes?.[key];
  }
  if (!isNativeColumnType(colType)) {
    return null;
  }
  const spanKey = SPAN_FIELD[filter.field];
  if (!spanKey) return null;
  return (span) => span?.[spanKey];
}

export function hasFilterValue(filter) {
  if (!filter?.field) return false;
  const op = filter.operator || "is";
  if (NO_VALUE_OP_SET.has(op)) return true;
  if (RANGE_OP_SET.has(op)) {
    return (
      Array.isArray(filter.value) &&
      filter.value.length >= 2 &&
      isPresentScalar(filter.value[0]) &&
      isPresentScalar(filter.value[1])
    );
  }
  if (Array.isArray(filter.value)) {
    return filter.value.some(isPresentScalar);
  }
  return isPresentScalar(filter.value);
}

export function isActiveSpanFilter(filter) {
  return hasFilterValue(filter) && resolveSpanField(filter) !== null;
}

export function splitSpanFilters(rows) {
  const applied = [];
  const notApplied = [];
  for (const row of rows || []) {
    if (!hasFilterValue(row)) continue;
    if (resolveSpanField(row) !== null) {
      applied.push(row);
    } else {
      notApplied.push(row);
    }
  }
  return { applied, notApplied };
}

function isMissingValue(value) {
  if (value === undefined || value === null || value === "") return true;
  if (Array.isArray(value) && value.length === 0) return true;
  return false;
}

function toFiniteNumber(value) {
  if (typeof value === "boolean" || value === "" || value === null) return NaN;
  const n = Number(value);
  return Number.isFinite(n) ? n : NaN;
}

function evaluatePositive(items, op, values, fieldType) {
  switch (op) {
    case "in":
    case "is":
    case "equals":
      return items.some((item) => {
        const useNumber = fieldType === "number" || typeof item === "number";
        const itemNum = useNumber ? toFiniteNumber(item) : NaN;
        const itemStr = String(item).toLowerCase();
        return values.some((v) => {
          if (useNumber && Number.isFinite(itemNum)) {
            const vNum = toFiniteNumber(v);
            if (Number.isFinite(vNum)) return itemNum === vNum;
          }
          return itemStr === String(v).toLowerCase();
        });
      });
    case "contains":
      if (fieldType === "array") {
        return items.some((item) => {
          const itemStr = String(item).toLowerCase();
          return values.some((v) => itemStr === String(v).toLowerCase());
        });
      }
      return items.some((item) => {
        const itemStr = String(item).toLowerCase();
        return values.some((v) => itemStr.includes(String(v).toLowerCase()));
      });
    case "starts_with":
      return items.some((item) => {
        const itemStr = String(item).toLowerCase();
        return values.some((v) => itemStr.startsWith(String(v).toLowerCase()));
      });
    case "ends_with":
      return items.some((item) => {
        const itemStr = String(item).toLowerCase();
        return values.some((v) => itemStr.endsWith(String(v).toLowerCase()));
      });
    case "greater_than":
    case "greater_than_or_equal":
    case "less_than":
    case "less_than_or_equal": {
      const target = toFiniteNumber(values[0]);
      if (!Number.isFinite(target)) return false;
      return items.some((item) => {
        const num = toFiniteNumber(item);
        if (!Number.isFinite(num)) return false;
        if (op === "greater_than") return num > target;
        if (op === "greater_than_or_equal") return num >= target;
        if (op === "less_than") return num < target;
        return num <= target;
      });
    }
    case "between": {
      const lo = toFiniteNumber(values[0]);
      const hi = toFiniteNumber(values[1]);
      if (!Number.isFinite(lo) || !Number.isFinite(hi)) return false;
      return items.some((item) => {
        const num = toFiniteNumber(item);
        return Number.isFinite(num) && num >= lo && num <= hi;
      });
    }
    default:
      return null;
  }
}

export function spanMatchesFilter(span, filter) {
  const read = resolveSpanField(filter);
  if (!read) return true;

  const op = filter.operator || "is";
  const rawVal = read(span);
  const missing = isMissingValue(rawVal);

  if (op === "is_null") return missing;
  if (op === "is_not_null") return !missing;

  const positiveOp = NEGATED_OP[op];
  const isNegated = Boolean(positiveOp);
  const effectiveOp = positiveOp || op;

  if (missing) {
    return isNegated;
  }

  const values = (
    Array.isArray(filter.value) ? filter.value : [filter.value]
  ).filter(isPresentScalar);
  if (values.length === 0) return true;

  const items = Array.isArray(rawVal) ? rawVal : [rawVal];
  const fieldType = normalizeFieldType(filter.fieldType, filter.attributeTypes);
  const matched = evaluatePositive(items, effectiveOp, values, fieldType);
  if (matched === null) return true;
  return isNegated ? !matched : matched;
}
