export const harnessJobKeys = {
  list: () => ["harness-jobs"] as const,
  detail: (jobId: string | null | undefined) => ["harness-job", jobId] as const,
};
