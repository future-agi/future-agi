// Both drawers cache by execution id, which survives a call replacement.
// Reset inactive entries too so reopening cannot render the previous attempt.
export function resetRunAnalysis(client, executionId) {
  for (const name of ["debug-analysis", "optimizer-analysis"]) {
    client.resetQueries({ queryKey: [name, executionId], exact: true });
  }
}
