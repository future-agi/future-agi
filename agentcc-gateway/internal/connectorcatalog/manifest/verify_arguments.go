package manifest

import (
	"encoding/json"
	"fmt"
	"slices"
)

// maxVerifyArguments bounds a verify tool's fixed arguments: they are one
// small read-only call, such as Shopify's { shop { name } } query.
const maxVerifyArguments = 2048

// verifyArgumentsProblems are what is wrong with args as the fixed arguments
// of the verify tool t (auth.verify.arguments). The tool must be read-only,
// as the probe requires, and args an object of the tool's own top-level
// properties that gives every required one, so the probe can call the tool
// with them as they are. The connectors runtime still checks them against
// the tool's input on every call, and a GraphQL query tool still refuses a
// document that is not queries only.
func verifyArgumentsProblems(t Tool, args json.RawMessage) []string {
	var out []string
	if !t.Annotations.ReadOnlyHint || t.Annotations.DestructiveHint {
		out = append(out, fmt.Sprintf("auth.verify.tool %s takes arguments, so it must be read-only", t.Name))
	}
	if len(args) > maxVerifyArguments {
		out = append(out, fmt.Sprintf("auth.verify.arguments are %d bytes; at most %d", len(args), maxVerifyArguments))
	}
	var given map[string]json.RawMessage
	if json.Unmarshal(args, &given) != nil || given == nil {
		return append(out, "auth.verify.arguments must be a JSON object")
	}
	var input struct {
		Properties map[string]json.RawMessage `json:"properties"`
		Required   []string                   `json:"required"`
	}
	_ = json.Unmarshal(t.InputSchema, &input)
	for _, name := range input.Required {
		if _, ok := given[name]; !ok {
			out = append(out, fmt.Sprintf("auth.verify.arguments leave out %s, which %s requires", name, t.Name))
		}
	}
	names := make([]string, 0, len(given))
	for name := range given {
		names = append(names, name)
	}
	slices.Sort(names)
	for _, name := range names {
		if _, ok := input.Properties[name]; !ok {
			out = append(out, fmt.Sprintf("auth.verify.arguments give %s, which %s does not take", name, t.Name))
		}
	}
	return out
}
