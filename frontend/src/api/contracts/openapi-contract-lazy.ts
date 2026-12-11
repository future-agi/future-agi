// The generated OpenAPI contract is several MB, so the app shell never imports
// it statically. Development builds load it before the API client is used;
// tests load it on the first check; production builds load it only when strict
// response checking is on.

type ContractValidation = typeof import("./openapi-contract");

export type LoadedOpenApiContract = {
  validation: ContractValidation;
  contract: { definitions: Record<string, unknown> };
};

let loaded: LoadedOpenApiContract | undefined;
let pending: Promise<LoadedOpenApiContract> | undefined;

export function loadOpenApiContract(): Promise<LoadedOpenApiContract> {
  pending ??= Promise.all([
    import("./openapi-contract"),
    import("./openapi-contract.generated"),
  ]).then(
    ([validation, generated]) =>
      (loaded = { validation, contract: generated.OPENAPI_CONTRACT }),
    (error) => {
      pending = undefined;
      throw error;
    },
  );
  return pending;
}

export const loadedOpenApiContract = (): LoadedOpenApiContract | undefined =>
  loaded;

// Development and test builds keep the request checks (strict unless
// VITE_API_CONTRACTS=off) and the response checks (warnings unless
// VITE_API_CONTRACT_STRICT_RESPONSES=true). Production builds skip the
// warn-only checks and keep only strict response checking when it is enabled.
// Read the flags inside the functions: Vite folds them in production builds,
// and tests can still stub them.
export const requestContractChecksEnabled = (): boolean =>
  import.meta.env.MODE !== "production";

export const responseContractChecksEnabled = (): boolean =>
  import.meta.env.MODE !== "production" ||
  import.meta.env.VITE_API_CONTRACT_STRICT_RESPONSES === "true";

// Synchronous once the contract has loaded; until then the check waits for it.
function withContract<T>(
  run: (validation: ContractValidation) => T,
): T | Promise<T> {
  if (loaded) return run(loaded.validation);
  return loadOpenApiContract().then(({ validation }) => run(validation));
}

export function checkRequestContract<T>(config: T): T | Promise<T> {
  if (!requestContractChecksEnabled()) return config;
  return withContract(
    (validation) => validation.assertContractedRequestConfig(config) as T,
  );
}

export function checkResponseContract<T>(response: T): T | Promise<T> {
  if (!responseContractChecksEnabled()) return response;
  return withContract(
    (validation) => validation.assertContractedResponse(response) as T,
  );
}

// Development builds wait for the contract here, so every check runs
// synchronously, as it did with a static import. Vite removes this branch from
// production builds. Tests (mode "test") skip it: most test files never send a
// checked request, and the first check loads the contract on demand.
if (import.meta.env.MODE !== "production" && import.meta.env.MODE !== "test")
  await loadOpenApiContract();
