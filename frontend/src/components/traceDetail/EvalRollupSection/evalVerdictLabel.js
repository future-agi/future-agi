export const evalVerdictLabel = (value) => {
  const verdict = typeof value === "string" ? value.toLowerCase() : value;
  if (verdict === true || verdict === "pass") return "Pass";
  if (verdict === false || verdict === "fail") return "Fail";
  if (Array.isArray(value)) return value.join(", ");
  return value == null ? "—" : String(value);
};
