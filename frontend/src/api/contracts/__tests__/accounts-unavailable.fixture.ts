import type {
  accountsPasswordResetInitiateCreateResponse503,
  accountsSignupCreateResponse503,
} from "../../../generated/api-contracts/api";

type Signup503 = accountsSignupCreateResponse503["data"];
type Reset503 = accountsPasswordResetInitiateCreateResponse503["data"];

export const responses = [
  {
    status: false,
    result: "The platform is still initializing; retry shortly.",
  },
  { status: false, result: { error_code: "LOGIN_SERVICE_UNAVAILABLE" } },
] satisfies (Signup503 & Reset503)[];

// @ts-expect-error Neither endpoint accepts a numeric account error code.
export const invalid: Signup503 | Reset503 = { result: { error_code: 503 } };

export function codeOf({ result }: Signup503 | Reset503): string | undefined {
  return typeof result === "object" ? result.error_code : undefined;
}
