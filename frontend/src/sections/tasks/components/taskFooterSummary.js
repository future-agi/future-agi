import { countNoun, pickNames, rowNames } from "./simpleSamplingPolicy";

// The one line on the left of the Create task footer: what the task will do,
// e.g. "1 evaluation · 25% of matching spans · new incoming data".
export function taskFooterSummary({
  evalsDetails,
  samplingRate,
  samplingPolicy,
  rowType,
  runType,
}) {
  const parts = [];
  const evals = Array.isArray(evalsDetails) ? evalsDetails.length : 0;
  parts.push(evals ? countNoun(evals, "evaluations") : "No evaluations yet");
  if (samplingPolicy && typeof samplingPolicy === "object") {
    const units = pickNames(samplingPolicy.sampling_unit);
    const rule = samplingPolicy.default || {};
    if (samplingPolicy.mode === "live" && Number.isFinite(Number(rule.rate))) {
      parts.push(`${Number(rule.rate)}% of matching ${units}`);
    } else if (Number.isSafeInteger(Number(rule.target_n))) {
      // A cap, not a count: the preview estimates how many exist now.
      parts.push(`up to ${countNoun(Number(rule.target_n), units)}`);
    } else {
      parts.push(`whole ${units}`);
    }
  } else if (samplingRate !== "" && Number.isFinite(Number(samplingRate))) {
    parts.push(`${Number(samplingRate)}% of matching ${rowNames(rowType)}`);
  }
  parts.push(runType === "continuous" ? "new incoming data" : "past data");
  return parts.join(" · ");
}
