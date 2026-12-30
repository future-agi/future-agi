// Rows have six places; the sum does not get more.
export const sumTierUsage = (tiers) =>
  Number(
    (tiers || []).reduce((sum, tier) => sum + (tier.usage || 0), 0).toFixed(6),
  );

// The invoice of a closed month names only what it charges, so the total of the server
// can leave out what such a month used free of charge. The tier rows have it.
export function readOverview(res) {
  const overview = res.data?.result;
  if (!Array.isArray(overview?.dimensions)) return overview;
  return {
    ...overview,
    dimensions: overview.dimensions.map((dim) => {
      const inRows = sumTierUsage(dim.tier_breakdown);
      // Rows are rounded to six places.
      if (inRows - (dim.current_usage || 0) < 0.0001) return dim;
      const hasOneUnit = dim.current_usage_raw === dim.current_usage;
      return {
        ...dim,
        current_usage: inRows,
        current_usage_raw: hasOneUnit ? inRows : dim.current_usage_raw,
        projected_usage: Math.max(inRows, dim.projected_usage || 0),
      };
    }),
  };
}
