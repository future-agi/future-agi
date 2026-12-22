import { useGetNodeTemplates } from "src/api/agent-playground/agent-playground";

/**
 * Make sure the node-templates list is fetched wherever a template-driven node
 * shows (read-only graphs have no palette to trigger it). The query fills the
 * template store that the registry reads; react-query dedupes the calls.
 */
export default function useLoadNodeTemplates() {
  useGetNodeTemplates();
}
