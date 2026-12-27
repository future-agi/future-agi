package anthropic

import (
	"bytes"
	"encoding/json"
)

// omittedFields lists the request fields of the Messages API that the
// conversion has no place for. A drop name becomes an HTTP header, so it comes
// from this list, never from the request. fallbacks is not here: the gateway's
// own routing reads it.
var omittedFields = []string{
	"billing_policy", "cache_control", "compaction", "container", "context_management", "diagnostics",
	"fallback_credit_token", "inference_geo", "mcp_servers", "resumption", "server_timeout_minutes",
	"service_tier", "speed", "thread",
}

// omittedFieldDrops names the fields that body sets and the conversion leaves
// out. A value that is the same as leaving the field out is not named.
func omittedFieldDrops(body []byte) []string {
	var request map[string]json.RawMessage
	if json.Unmarshal(body, &request) != nil {
		return nil
	}
	var drops []string
	for _, name := range omittedFields {
		switch string(bytes.TrimSpace(request[name])) {
		case "", "null", "[]", "{}", `""`, `"auto"`, `"standard"`:
		default:
			drops = append(drops, name+"_unsupported")
		}
	}
	if someToolHasExamples(request["tools"]) {
		drops = append(drops, "input_examples_unsupported")
	}
	return drops
}

// someToolHasExamples reports whether a tool shows the model examples of its input, for
// which only Anthropic's own API has a place:
// https://platform.claude.com/docs/en/agents-and-tools/tool-use/define-tools
func someToolHasExamples(raw json.RawMessage) bool {
	var tools []struct {
		InputExamples []json.RawMessage `json:"input_examples"`
	}
	if !bytes.Contains(raw, []byte(`"input_examples"`)) || json.Unmarshal(raw, &tools) != nil {
		return false
	}
	for _, tool := range tools {
		if len(tool.InputExamples) > 0 {
			return true
		}
	}
	return false
}
