// The absent-path guard snapshots path claims at import time. These hook
// fixtures exercise a build in which runs are admitted but history is not.
export function withoutVersionListPath(registry) {
  return {
    ...registry,
    madeRealPathTemplates: (...args) => {
      const paths = registry.madeRealPathTemplates(...args);
      paths.delete("/model-hub/datasets/{dataset_id}/versions/");
      return paths;
    },
  };
}
