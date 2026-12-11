import { getAnnotationForSpanId } from "./prototype-observe-handlers/getAnnotaionForSpanId";
import { uploadFile } from "./model-hub-handlers/uploadFile";
import { createVersion } from "./agent-playground-handlers/createVersion";
import { envVisibilityHandlers } from "./env-visibility-handlers/handlers";

export const handlers = [
  getAnnotationForSpanId,
  uploadFile,
  createVersion,
  // Env values that are not secrets, until the backend has them.
  ...(import.meta.env.VITE_MOCK_ENV_VISIBILITY === "true"
    ? envVisibilityHandlers
    : []),
];
