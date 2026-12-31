/**
 * Whether the server said that a prompt no longer exists. It refuses the
 * versions of a deleted prompt with 400 "Template not found." and one of those
 * versions with 404 (test_deleted_prompt_steps.py), however often it is asked.
 */
export const isPromptGone = (error) =>
  error?.statusCode === 404 ||
  (error?.statusCode === 400 && error?.detail === "Template not found.");

/**
 * Query options of a read about a prompt that a step may have outlived: asked
 * while `wanted`, and never again once the prompt is known to be gone.
 */
export const untilPromptGone = (wanted) => ({
  enabled: (query) => Boolean(wanted) && !isPromptGone(query.state.error),
  retry: (failures, error) => failures < 1 && !isPromptGone(error),
  // Keeps that answer while the step is closed.
  gcTime: 30 * 60 * 1000,
});
