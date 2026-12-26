// Answers of `GET /model-hub/r4/runs/<id>/paths/` as a server sent them: two
// runs of one prompt experiment (4 rows, one step each) and a run of an
// endpoint, which records no traces. Served.test checks them against the
// API contract; change a copy, never these.
export const PROMPT_RUN = JSON.parse(
  `{"run_id":"e7010d3d-28f6-58ec-95b5-dad30c662ef2","label":"#13","scored":4,"attempts":4,"failed":1,"node_source":"span_names","paths":[{"id":"gpt-4o","key":"p1","steps":[{"name":"gpt-4o","repeat":1}],"attempts":4,"failed":1,"share":1,"fail_share":0.25,"example_rows":["eff21b4b-9faf-53d1-8d8e-c403be00c42e","524bce01-8b90-56d1-8907-de00526b3c76","da49ee5d-17b2-5ca3-adb5-c4b27c41c794","fc97954b-16ac-5206-8415-cbef99989f01"],"example_labels":["3","1","2","4"],"example_count":4}],"graph":{"nodes":[{"id":"__start__","name":"Start","type":"start","span_count":0,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"failing_checks":{}},{"id":"gpt-4o","name":"gpt-4o","type":"llm","span_count":4,"avg_latency_ms":0,"total_tokens":56,"total_cost":0.000348,"error_count":1,"trace_count":4,"failing_checks":{}},{"id":"__end__","name":"End","type":"end","span_count":0,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"failing_checks":{"Short answer":1}}],"edges":[{"source":"__start__","target":"gpt-4o","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"is_self_loop":false},{"source":"gpt-4o","target":"__end__","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"is_self_loop":false}],"path_edges":[{"source":"__start__","target":"gpt-4o","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"is_self_loop":false},{"source":"gpt-4o","target":"__end__","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":1,"trace_count":4,"is_self_loop":false}]}}`,
);

export const OTHER_PROMPT_RUN = JSON.parse(
  `{"run_id":"841ae4ce-ee85-5dbb-8ea1-e3351087654e","label":"#14","scored":4,"attempts":4,"failed":4,"node_source":"span_names","paths":[{"id":"gpt-4o","key":"p1","steps":[{"name":"gpt-4o","repeat":1}],"attempts":4,"failed":4,"share":1,"fail_share":1,"example_rows":["524bce01-8b90-56d1-8907-de00526b3c76","da49ee5d-17b2-5ca3-adb5-c4b27c41c794","eff21b4b-9faf-53d1-8d8e-c403be00c42e","fc97954b-16ac-5206-8415-cbef99989f01"],"example_labels":["1","2","3","4"],"example_count":4}],"graph":{"nodes":[{"id":"__start__","name":"Start","type":"start","span_count":0,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"failing_checks":{}},{"id":"gpt-4o","name":"gpt-4o","type":"llm","span_count":4,"avg_latency_ms":0,"total_tokens":56,"total_cost":0.000348,"error_count":4,"trace_count":4,"failing_checks":{}},{"id":"__end__","name":"End","type":"end","span_count":0,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"failing_checks":{"Short answer":4}}],"edges":[{"source":"__start__","target":"gpt-4o","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"is_self_loop":false},{"source":"gpt-4o","target":"__end__","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"is_self_loop":false}],"path_edges":[{"source":"__start__","target":"gpt-4o","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"is_self_loop":false},{"source":"gpt-4o","target":"__end__","transition_count":4,"avg_latency_ms":0,"total_tokens":0,"total_cost":0,"error_count":4,"trace_count":4,"is_self_loop":false}]}}`,
);

export const TRACELESS_RUN = JSON.parse(
  `{"run_id":"6f4faf83-f001-53b0-9c1d-043f770df608","label":"#12","scored":4,"attempts":0,"failed":0,"node_source":"span_names","paths":[],"graph":{"nodes":[],"edges":[],"path_edges":[]}}`,
);

/** The error body of the server (tfc build_error_envelope). */
export const errorBody = (code, message) => ({
  status: false,
  type: code === "not_found" ? "not_found" : "api_error",
  code,
  detail: message,
  message,
  error: message,
  result: message,
});

/** What an address the server does not know answers. */
export const UNKNOWN_ADDRESS =
  '\n<!doctype html>\n<html lang="en">\n<head>\n  <title>Not Found</title>\n</head>\n<body>\n  <h1>Not Found</h1><p>The requested resource was not found on this server.</p>\n</body>\n</html>\n';
