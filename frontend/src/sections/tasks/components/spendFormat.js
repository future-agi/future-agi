// Spend and token counts as the task form shows them: USD with two decimals,
// "<$0.01" under a cent (the exact amount goes in the tooltip), and token
// counts with thousands separators.

const toNumber = (value) => {
  if (value == null || value === "" || typeof value === "boolean") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
};

export function formatSpend(value, missing = "—") {
  const amount = toNumber(value);
  if (amount == null) return missing;
  if (amount === 0) return "$0.00";
  const abs = Math.abs(amount);
  if (abs < 0.01) return amount < 0 ? "-<$0.01" : "<$0.01";
  return `${amount < 0 ? "-" : ""}$${abs.toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

const tokenCount = new Intl.NumberFormat("en-US");

export function formatTokenCount(value, missing = "—") {
  const count = toNumber(value);
  return count == null ? missing : tokenCount.format(count);
}

// "162 tokens (82 in, 80 out)"; the out count is the rest of the total when
// the row does not carry it.
export function formatTokens(total, input, output, missing = "—") {
  const all = toNumber(total);
  if (all == null) return missing;
  const head = `${formatTokenCount(all)} ${all === 1 ? "token" : "tokens"}`;
  const inN = toNumber(input);
  if (inN == null) return head;
  const outN = toNumber(output) ?? Math.max(0, all - inN);
  return `${head} (${formatTokenCount(inN)} in, ${formatTokenCount(outN)} out)`;
}
