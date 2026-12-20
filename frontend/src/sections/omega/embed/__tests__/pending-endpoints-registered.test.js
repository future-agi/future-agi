import { describe, expect, it } from "vitest";

import {
  isApiContractExceptionPath,
  isContractedApiPath,
} from "src/api/contracts/api-surface";

import { SESSION_EXCHANGE_PATH as CONSOLE_SESSION_EXCHANGE_PATH } from "../../console/session-assertion";
import { SESSION_EXCHANGE_PATH as SHARED_SESSION_EXCHANGE_PATH } from "../../shared/sessionAssertion";
import { CONSOLE_MODELS_PATH, RUN_AUTHORIZATIONS_PATH } from "../host-models";
import {
  STEPUP_PASSKEY_OPTIONS_PATH,
  STEPUP_PASSKEY_PATH,
  STEPUP_PASSWORD_PATH,
} from "../reauth-stepup";

// The embed calls these routes through injected get/post helpers, which the
// API surface usage check cannot follow. Each one must be in the generated
// contract or listed as a pending exception, so the contract checks see it.
const EMBED_HOST_PATHS = {
  CONSOLE_MODELS_PATH,
  RUN_AUTHORIZATIONS_PATH,
  STEPUP_PASSWORD_PATH,
  STEPUP_PASSKEY_OPTIONS_PATH,
  STEPUP_PASSKEY_PATH,
  CONSOLE_SESSION_EXCHANGE_PATH,
  SHARED_SESSION_EXCHANGE_PATH,
};

describe("embed host endpoints", () => {
  it.each(Object.entries(EMBED_HOST_PATHS))(
    "%s is contracted or a registered pending exception",
    (_name, path) => {
      expect(
        isContractedApiPath(path) || isApiContractExceptionPath(path),
      ).toBe(true);
    },
  );
});
