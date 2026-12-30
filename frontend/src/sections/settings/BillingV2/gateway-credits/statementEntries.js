const micros = (value) => Math.round(Number(value || 0) * 1e6);

/**
 * What else changed the balance in the month, so that the lines lead from the
 * opening to the closing balance. A reply that does not name platform usage has
 * it in the closing balance only.
 */
export function otherEntriesOf(data) {
  if (!data) return [];
  const named = [
    { label: "Platform usage", amount: -Number(data.platform_usage_usd || 0) },
    { label: "Other changes", amount: Number(data.other_adjustments_usd || 0) },
  ];
  const list = (value) => (Array.isArray(value) ? value : []);
  const known =
    micros(data.opening_balance) +
    Object.values(data.credits_by_kind || {}).reduce(
      (sum, amount) => sum + micros(amount),
      0,
    ) -
    list(data.spend_by_model).reduce(
      (sum, line) => sum + micros(line.spend_usd),
      0,
    ) +
    named.reduce((sum, { amount }) => sum + micros(amount), 0);
  const rest =
    data.closing_balance == null ? 0 : micros(data.closing_balance) - known;
  return [
    ...named,
    { label: "Platform usage and other changes", amount: rest / 1e6 },
  ].filter(({ amount }) => micros(amount) !== 0);
}
