/* eslint-env node */
/* eslint-disable no-console */
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import prettier from "prettier";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendRoot = path.resolve(__dirname, "..");
const repoRoot = path.resolve(frontendRoot, "..");
const swaggerPath = path.join(
  repoRoot,
  "api_contracts",
  "openapi",
  "swagger.json",
);
const outputPath = path.join(
  frontendRoot,
  "src",
  "api",
  "contracts",
  "openapi-contract.generated.js",
);
const readQueryRoutesPath = path.join(
  frontendRoot,
  "src",
  "api",
  "contracts",
  "read-query-routes.generated.ts",
);
const strictBodyPath = path.join(
  frontendRoot,
  "src",
  "api",
  "contracts",
  "strict-body.generated.js",
);

const swagger = JSON.parse(fs.readFileSync(swaggerPath, "utf8"));
const neededDefinitionNames = new Set();
const bodyDefinitionNames = new Set();

function definitionName(ref) {
  const match = String(ref || "").match(/^#\/definitions\/(.+)$/);
  return match?.[1] || null;
}

function collectRefs(schema) {
  if (!schema || typeof schema !== "object") return;
  if (Array.isArray(schema)) {
    schema.forEach(collectRefs);
    return;
  }
  const name = definitionName(schema.$ref);
  if (name) neededDefinitionNames.add(name);
  Object.values(schema).forEach(collectRefs);
}

function collectBodyRefs(schema) {
  if (!schema || typeof schema !== "object") return;
  if (Array.isArray(schema)) {
    schema.forEach(collectBodyRefs);
    return;
  }
  const name = definitionName(schema.$ref);
  if (name) bodyDefinitionNames.add(name);
  Object.values(schema).forEach(collectBodyRefs);
}

const BODY_SCHEMA_KEYS = new Set([
  "$ref",
  "additionalProperties",
  "items",
  "properties",
  "type",
]);

function compactBodySchema(schema) {
  if (!schema || typeof schema !== "object") return schema;
  if (Array.isArray(schema)) return schema.map(compactBodySchema);

  const compact = {};
  for (const key of BODY_SCHEMA_KEYS) {
    if (!Object.hasOwn(schema, key)) continue;
    if (key === "properties") {
      compact.properties = Object.fromEntries(
        Object.entries(schema.properties || {}).map(([name, value]) => [
          name,
          compactBodySchema(value),
        ]),
      );
    } else if (key === "items" || key === "additionalProperties") {
      compact[key] = compactBodySchema(schema[key]);
    } else {
      compact[key] = schema[key];
    }
  }
  return compact;
}

const DOC_METADATA_KEYS = new Set(["title", "description"]);
const SCHEMA_ARRAY_KEYS = new Set([
  "allOf",
  "anyOf",
  "oneOf",
  "x-anyOf",
  "x-oneOf",
  "x-one-of",
]);

function stripDocMetadata(schema) {
  if (!schema || typeof schema !== "object") return schema;
  if (Array.isArray(schema)) return schema.map(stripDocMetadata);

  const cleaned = {};
  for (const [key, value] of Object.entries(schema)) {
    if (DOC_METADATA_KEYS.has(key)) continue;

    if (
      key === "properties" &&
      value &&
      typeof value === "object" &&
      !Array.isArray(value)
    ) {
      cleaned.properties = Object.fromEntries(
        Object.entries(value).map(([propertyName, propertySchema]) => [
          propertyName,
          stripDocMetadata(propertySchema),
        ]),
      );
    } else if (key === "items") {
      cleaned.items = stripDocMetadata(value);
    } else if (
      key === "additionalProperties" &&
      value &&
      typeof value === "object"
    ) {
      cleaned.additionalProperties = stripDocMetadata(value);
    } else if (SCHEMA_ARRAY_KEYS.has(key) && Array.isArray(value)) {
      cleaned[key] = value.map(stripDocMetadata);
    } else {
      cleaned[key] = value;
    }
  }
  return cleaned;
}

function formatObjectEntries(record) {
  const keys = Object.keys(record);
  if (keys.length === 0) return "{}";
  return `{\n${keys
    .map((key) => `    ${JSON.stringify(key)}: ${JSON.stringify(record[key])}`)
    .join(",\n")}\n  }`;
}

function queryParameterSchema(parameter) {
  const schema = {};
  [
    "type",
    "format",
    "enum",
    "items",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "minItems",
    "maxItems",
    "default",
  ].forEach((key) => {
    if (parameter[key] !== undefined) schema[key] = parameter[key];
  });
  return stripDocMetadata(schema);
}

const endpoints = {};

Object.keys(swagger.paths || {})
  .sort()
  .forEach((pathName) => {
    const pathSpec = swagger.paths[pathName] || {};
    const methods = {};
    Object.entries(pathSpec).forEach(([method, operation]) => {
      if (method === "parameters") return;
      const parameters = operation.parameters || [];
      const bodyParameter = parameters.find(
        (parameter) => parameter.in === "body",
      );
      const queryParameters = Object.fromEntries(
        parameters
          .filter((parameter) => parameter.in === "query")
          .map((parameter) => [
            parameter.name,
            {
              required: Boolean(parameter.required),
              schema: queryParameterSchema(parameter),
            },
          ]),
      );
      const responses = Object.fromEntries(
        Object.entries(operation.responses || {})
          .filter(([, response]) => response?.schema)
          .map(([statusCode, response]) => [
            statusCode,
            stripDocMetadata(response.schema),
          ]),
      );

      if (bodyParameter?.schema) {
        collectRefs(bodyParameter.schema);
        collectBodyRefs(bodyParameter.schema);
      }
      Object.values(queryParameters).forEach((parameter) =>
        collectRefs(parameter.schema),
      );
      Object.values(responses).forEach(collectRefs);

      methods[method] = {
        operationId: operation.operationId || null,
        ...(operation["x-read-query-post"] && { readQueryPost: true }),
        // What an operation doesn't have is left out: with thousands of them,
        // writing it out took the file to its size budget.
        ...(operation["x-runtime-request-validation"] && {
          runtimeRequestValidation: true,
        }),
        ...(operation["x-runtime-response-validation"] && {
          runtimeResponseValidation: true,
        }),
        ...(bodyParameter?.schema && {
          requestBody: stripDocMetadata(bodyParameter.schema),
        }),
        ...(Object.keys(queryParameters).length && { queryParameters }),
        responses,
      };
    });
    endpoints[pathName] = methods;
  });

const definitions = {};
const danglingDefinitions = [];
const pending = [...neededDefinitionNames].sort();
while (pending.length) {
  const name = pending.shift();
  if (definitions[name]) continue;
  const definition = swagger.definitions?.[name];
  if (!definition) {
    danglingDefinitions.push(name);
    continue;
  }
  definitions[name] = stripDocMetadata(definition);

  const before = neededDefinitionNames.size;
  collectRefs(definition);
  if (neededDefinitionNames.size !== before) {
    [...neededDefinitionNames]
      .filter(
        (nextName) => !definitions[nextName] && !pending.includes(nextName),
      )
      .sort()
      .forEach((nextName) => pending.push(nextName));
  }
}

if (danglingDefinitions.length > 0) {
  console.error(
    `api_contracts/openapi/swagger.json contains ${danglingDefinitions.length} dangling #/definitions/ reference(s): ${danglingDefinitions.sort().join(", ")}`,
  );
  process.exit(1);
}

const bodyDefinitions = {};
const danglingBodyDefinitions = [];
const bodyPending = [...bodyDefinitionNames].sort();
while (bodyPending.length) {
  const name = bodyPending.shift();
  if (bodyDefinitions[name]) continue;
  const definition = swagger.definitions?.[name];
  if (!definition) {
    danglingBodyDefinitions.push(name);
    continue;
  }
  bodyDefinitions[name] = compactBodySchema(definition);

  const before = bodyDefinitionNames.size;
  collectBodyRefs(definition);
  if (bodyDefinitionNames.size !== before) {
    [...bodyDefinitionNames]
      .filter(
        (nextName) =>
          !bodyDefinitions[nextName] && !bodyPending.includes(nextName),
      )
      .sort()
      .forEach((nextName) => bodyPending.push(nextName));
  }
}

if (danglingBodyDefinitions.length > 0) {
  console.error(
    `api_contracts/openapi/swagger.json contains ${danglingBodyDefinitions.length} dangling body #/definitions/ reference(s): ${danglingBodyDefinitions.sort().join(", ")}`,
  );
  process.exit(1);
}

const bodyPaths = Object.keys(endpoints).map((pathName) => [
  pathName,
  Object.keys(endpoints[pathName]).sort(),
]);
const requestBodies = Object.fromEntries(
  Object.entries(endpoints)
    .map(([pathName, methods]) => [
      pathName,
      Object.fromEntries(
        Object.entries(methods)
          .filter(([, operation]) => operation.requestBody)
          .map(([method, operation]) => [
            method,
            compactBodySchema(operation.requestBody),
          ]),
      ),
    ])
    .filter(([, methods]) => Object.keys(methods).length > 0),
);

const formatBodyPaths = (paths) =>
  `[\n${paths
    .map(
      ([pathName, methods]) =>
        `    [${JSON.stringify(pathName)}, ${JSON.stringify(methods)}]`,
    )
    .join(",\n")}\n  ]`;

const strictBody = `// DO NOT EDIT THIS FILE DIRECTLY.
// Generated from ../../../../api_contracts/openapi/swagger.json.
// This compact manifest keeps request-body field checks out of page bundles.

export const STRICT_BODY_CONTRACT = Object.freeze({
  "paths": ${formatBodyPaths(bodyPaths)},
  "requestBodies": ${formatObjectEntries(requestBodies)},
  "definitions": ${formatObjectEntries(bodyDefinitions)}
});
`;

const contract = {
  generatedFrom: "api_contracts/openapi/swagger.json",
  swaggerVersion: swagger.swagger || swagger.openapi || null,
  endpoints,
  definitions,
};

const body = `// DO NOT EDIT THIS FILE DIRECTLY.
// Generated from ../../../../api_contracts/openapi/swagger.json.
// Update Django serializers/views, run the Swagger generator, then run \`yarn contracts:generate\` from frontend.

export const OPENAPI_CONTRACT = Object.freeze({
  "generatedFrom": ${JSON.stringify(contract.generatedFrom)},
  "swaggerVersion": ${JSON.stringify(contract.swaggerVersion)},
  "endpoints": ${formatObjectEntries(contract.endpoints)},
  "definitions": ${formatObjectEntries(contract.definitions)}
});
`;

// readQuery() in src/utils/axios.js only needs to know which reads send their
// query as a POST body. The full contract matcher (findOpenApiEndpoint in
// openapi-contract.js) tries path templates from most to least specific, so
// emit the POST-read templates plus every template it would try first for the
// same URL, in that order. The app then routes reads without loading the
// full contract.
const PATH_PARAM_RE = /\{([^}]+)\}/g;

function pathGroup(template) {
  return template.split("/").filter(Boolean)[0] || "root";
}

function pathSpecificity(template) {
  const segments = template.split("/").filter(Boolean);
  const paramCount = (template.match(PATH_PARAM_RE) || []).length;
  return {
    staticSegmentCount: segments.length - paramCount,
    paramCount,
    length: template.length,
  };
}

function comparePathSpecificity(a, b) {
  const left = pathSpecificity(a);
  const right = pathSpecificity(b);

  if (left.staticSegmentCount !== right.staticSegmentCount) {
    return right.staticSegmentCount - left.staticSegmentCount;
  }
  if (left.paramCount !== right.paramCount) {
    return left.paramCount - right.paramCount;
  }
  return right.length - left.length;
}

// Conservative: a parameter never matches "/", so templates with a different
// number of slashes, or with different fixed segments, cannot match one URL.
function mayMatchSameUrl(a, b) {
  const left = a.split("/");
  const right = b.split("/");
  return (
    left.length === right.length &&
    left.every(
      (segment, index) =>
        segment.includes("{") ||
        right[index].includes("{") ||
        segment === right[index],
    )
  );
}

const isReadQueryPost = (template) =>
  Boolean(endpoints[template].post?.readQueryPost);
const orderedTemplates = Object.keys(endpoints).sort(comparePathSpecificity);
const readQueryRoutes = orderedTemplates
  .filter(
    (template, index) =>
      isReadQueryPost(template) ||
      orderedTemplates
        .slice(index + 1)
        .some(
          (later) =>
            isReadQueryPost(later) &&
            pathGroup(later) === pathGroup(template) &&
            mayMatchSameUrl(template, later),
        ),
  )
  .map((template) => [template, isReadQueryPost(template)]);

const readQueryRoutesRawBody = `// DO NOT EDIT THIS FILE DIRECTLY.
// Generated from ../../../../api_contracts/openapi/swagger.json by scripts/generate-openapi-contract.mjs.
// Update Django serializers/views, run the Swagger generator, then run \`yarn contracts:generate\` from frontend.

// Path templates readQuery() matches, in the order the full contract matcher
// tries them. \`true\` marks reads sent as POST; \`false\` marks a template that
// would match first and keeps that URL on GET.
export const READ_QUERY_ROUTES: ReadonlyArray<readonly [string, boolean]> = ${JSON.stringify(readQueryRoutes)};
`;
const readQueryRoutesBody = await prettier.format(readQueryRoutesRawBody, {
  filepath: readQueryRoutesPath,
});

const outputs = [
  [outputPath, body],
  [readQueryRoutesPath, readQueryRoutesBody],
  [strictBodyPath, strictBody],
];

if (process.argv.includes("--check")) {
  const stale = outputs.filter(
    ([file, expected]) =>
      (fs.existsSync(file) ? fs.readFileSync(file, "utf8") : "") !== expected,
  );
  if (stale.length) {
    for (const [file] of stale) {
      console.error(
        `${path.basename(file)} is out of date. Run \`yarn contracts:generate\`.`,
      );
    }
    process.exit(1);
  }
  process.exit(0);
}

for (const [file, contents] of outputs) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, contents);
}
