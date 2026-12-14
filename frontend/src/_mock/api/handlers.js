import { getAnnotationForSpanId } from "./prototype-observe-handlers/getAnnotaionForSpanId";
import { uploadFile } from "./model-hub-handlers/uploadFile";
import { createVersion } from "./agent-playground-handlers/createVersion";
import { rlTrainingHandlers } from "./rl-training-handlers";

export const handlers = [
  getAnnotationForSpanId,
  uploadFile,
  createVersion,
  ...rlTrainingHandlers,
];
