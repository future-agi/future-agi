import { csvCell } from "../explore/topicsCsv";

// Export only the displayed aggregate series and grouped evidence. A saved
// explanation may include conversation text and per-session links elsewhere.
export function topicEvidenceCsv(explanation) {
  const { metric, window } = explanation.request;
  const { series, topic_evidence: groups = [] } = explanation.result;
  const source = metric.run_id ? "report" : "live";
  const subject = [
    metric.name,
    source,
    metric.id,
    series?.unit,
    window.start,
    window.end,
  ];
  const rows = [
    [
      "Topic",
      "Source",
      "Measure",
      "Unit",
      "Start (UTC)",
      "End (exclusive)",
      "Breakdown",
      "Value",
      "Observations",
      "Reading",
    ],
    ...(series?.points ?? []).map((p) => [
      ...subject,
      window.bucket,
      p.t,
      p.n,
      p.value,
    ]),
    ...groups.flatMap((dimension) =>
      dimension.groups.map((g) => [
        ...subject,
        dimension.key,
        g.label,
        g.n,
        g.value,
      ]),
    ),
  ];
  return rows.map((row) => row.map(csvCell).join(",")).join("\n");
}
