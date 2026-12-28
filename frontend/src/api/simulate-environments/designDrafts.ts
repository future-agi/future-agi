import type { QueryClient } from "@tanstack/react-query";

/** What the reads of a design draft's environment answer, shaped like the API's. */
export interface DesignAnswers {
  versions: object;
  drafts: object;
  review: { changes: object[] };
  scenarioRows: object[];
}

/** Whether an environment id is a design draft's, not a real environment. */
export const isDesignEnvId = (id: unknown): boolean =>
  typeof id === "string" && id.startsWith("design-");

// Writes a design's environment can't take until it's on the server.
export const designNotSaved = () =>
  Object.assign(
    new Error("UI only: this environment isn't on the server yet."),
    {
      statusCode: 409,
      error: "design_not_on_server",
    },
  );

// A draft lives in this browser only, so the open workspace puts its answers here
// and the hooks read them instead of the server.
export const designAnswersKey = (envId: string) =>
  ["design-environment-answers", envId] as const;

export const readDesignAnswers = (
  queryClient: QueryClient,
  envId: string,
): DesignAnswers => {
  const answers = queryClient.getQueryData<DesignAnswers>(
    designAnswersKey(envId),
  );
  if (!answers) throw designNotSaved();
  return answers;
};
