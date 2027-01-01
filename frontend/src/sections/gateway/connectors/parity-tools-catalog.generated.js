import { PACKED_TOOLS_PART1 } from "./parity-tools-catalog.part1.js";
import { PACKED_TOOLS_PART2 } from "./parity-tools-catalog.part2.js";
import { MCP_REMOTE_CONNECTORS_DATA } from "./parity-tools-catalog.part3.js";

export const CATALOG_PARITY_STATS = Object.freeze({"schema":"omega-enterprise-connectors/v2","version":"2026.12.31.5","connectorCount":2404,"listedConnectorCount":2404,"catalogProviderCount":2469,"verifiedConnectorCount":0,"nativeApiConnectorCount":1532,"nativeApiOnlyConnectorCount":1447,"dualConnectorCount":85,"mcpRemoteConnectorCount":757,"mcpLocalConnectorCount":115,"officialMcpBackedCount":957,"toolCount":25480,"catalogInlineToolCount":25480,"indexedSchemaToolCount":27029,"verticalCounts":{"ai_search":113,"analytics_bi":63,"automation_workflow":61,"cloud_infra":82,"communications":72,"crm":93,"customer_support":72,"data":131,"databases":80,"design_creative":73,"devtools_testing":74,"ecommerce":72,"engineering":158,"erp_accounting":78,"finance":101,"healthcare_bio":70,"hr_recruiting":58,"hr_security":75,"iot_hardware":71,"legal_compliance":78,"logistics_supply":69,"marketing":126,"observability":74,"payments_billing":78,"productivity":161,"real_estate_travel":71,"security_iam":78,"social_media":72},"authSchemeCounts":{"api_key":661,"basic":170,"bearer":939,"none":2,"oauth2":632},"adapterCounts":{"dual-rest-mcp":85,"mcp-local":115,"mcp-remote":757,"native-graphql":1,"native-rest":1446}});
const PACKED_TOOLS = { ...PACKED_TOOLS_PART1, ...PACKED_TOOLS_PART2 };
const POSTURES = { a: "auto", k: "ask", d: "deny" };
function unpackTools(packed) {
  const out = {};
  for (const [slug, [baseUrl, rows]] of Object.entries(packed)) {
    out[slug] = rows.map(([name, title, description, method, path, flags, params]) => ({
      name,
      title,
      description,
      method,
      path,
      baseUrl,
      readOnly: flags[0] === "1",
      destructive: flags[1] === "1",
      idempotent: flags[2] === "1",
      posture: POSTURES[flags[3]] || "ask",
      params,
    }));
  }
  return Object.freeze(out);
}
export const PARITY_APP_TOOLS = unpackTools(PACKED_TOOLS);
export const MCP_REMOTE_CONNECTORS = MCP_REMOTE_CONNECTORS_DATA;
