package piiscrub

import "strings"

// keyContentExact holds attribute names whose values are content whatever
// the other rules say. They are compared with the lower-cased key, so any
// letter case matches.
var keyContentExact = map[string]struct{}{
	"fi.llm.input":                     {},
	"fi.llm.output":                    {},
	"raw.input":                        {},
	"raw.output":                       {},
	"query":                            {},
	"response":                         {},
	"gen_ai.tool.call.arguments":       {},
	"gen_ai.tool.call.result":          {},
	"gen_ai.tool.description":          {},
	"gen_ai.tool.definitions":          {},
	"gen_ai.agent.description":         {},
	"gen_ai.system_instructions":       {},
	"gen_ai.choice":                    {},
	"gen_ai.audio.transcript":          {},
	"gen_ai.voice.transcript":          {},
	"gen_ai.voice.summary":             {},
	"gen_ai.voice.from_number":         {},
	"gen_ai.voice.to_number":           {},
	"gen_ai.retrieval.query":           {},
	"gen_ai.retrieval.documents":       {},
	"gen_ai.reranker.query":            {},
	"gen_ai.reranker.input_documents":  {},
	"gen_ai.reranker.output_documents": {},
	"gen_ai.computer_use.text":         {},
	"gen_ai.computer_use.result":       {},
	"gen_ai.evaluation.explanation":    {},
	"gen_ai.guardrail.result":          {},
	"gen_ai.guardrail.modified_output": {},
	"llm.tools":                        {},
	"audio.transcript":                 {},
	"retrieval.documents":              {},
	"reranker.query":                   {},
	"reranker.input_documents":         {},
	"reranker.output_documents":        {},
}

// These attributes describe call endpoints even when the string would not
// be recognized as a number on its own.
func keyIsCallNumber(key string) bool {
	switch keyLower(key) {
	case "gen_ai.voice.from_number", "gen_ai.voice.to_number":
		return true
	}
	return false
}

// keyConverterInputOutput holds the names the collector's converter reads
// into a span's input and output columns in addition to the rules above.
// They are compared with the lower-cased key.
var keyConverterInputOutput = map[string]struct{}{
	"span.input":  {},
	"span.output": {},
}

// keyContentSubstrings mark a lower-cased key as content when no structural
// suffix matched first.
var keyContentSubstrings = []string{
	"input.value",
	"output.value",
	".content",
	".text",
	".body",
	"message",
	"user.query",
	"completion",
	"prompt",
	"function.arguments",
}

// keyStructuralSuffixes mark a lower-cased key as structural (never
// scanned) unless it is an exact content name or an adapter content key.
var keyStructuralSuffixes = []string{
	".role",
	".kind",
	".model",
	".name",
	".type",
	".status",
	".finish_reason",
	".tool_call_id",
	".function.name",
	".embedding.model",
}

// keyAdapterContentPrefixes are attributes some SDK adapters store under the
// name they were sent with: the input, output and metadata of a traced
// entity. A key that starts with one of them (case-sensitive) is content,
// whatever its suffix.
var keyAdapterContentPrefixes = []string{
	"traceloop.entity.input",
	"traceloop.entity.output",
	"traceloop.association.properties",
	"langfuse.observation.input",
	"langfuse.observation.output",
	"langfuse.observation.metadata",
	"langfuse.trace.input",
	"langfuse.trace.output",
	"langfuse.trace.metadata",
}

// IsContentKey reports whether the value of the attribute named key is
// likely to hold user or model text and must therefore be scanned.
//
// A key is content when any of the following holds:
//   - it starts with one of the adapter content prefixes (case-sensitive);
//   - its lower-cased form is one of the exact content names, span.input,
//     span.output, or a dotted child of user.metadata;
//   - its lower-cased form does not end with a structural suffix (.role,
//     .name, .model, ...) and contains a content substring (input.value,
//     message, prompt, ...).
//
// Lower-casing follows Python's str.lower for the one code point where Go's
// simple case mapping differs in a way that matters here: U+0130 becomes
// "i" followed by U+0307, so it can never form an ASCII suffix or substring.
func IsContentKey(key string) bool {
	for _, prefix := range keyAdapterContentPrefixes {
		if strings.HasPrefix(key, prefix) {
			return true
		}
	}
	lower := keyLower(key)
	// Flattened end-user metadata arrives under dotted attribute names where
	// even a structural suffix such as .name is free text (whole user.metadata
	// is covered by IsWholeValueKey).
	if strings.HasPrefix(lower, "user.metadata.") {
		return true
	}
	if _, ok := keyContentExact[lower]; ok {
		return true
	}
	if _, ok := keyConverterInputOutput[lower]; ok {
		return true
	}
	for _, suffix := range keyStructuralSuffixes {
		if strings.HasSuffix(lower, suffix) {
			return false
		}
	}
	for _, sub := range keyContentSubstrings {
		if strings.Contains(lower, sub) {
			return true
		}
	}
	return false
}

// keyWholeValueExact holds the attributes conversion stores as a span's or an
// end user's metadata, and those it reads a span's model, provider, operation
// name, request parameters and tags columns from, including the copies some
// adapters keep of the provider, the request parameters and the tags. They are
// compared with the lower-cased key, so any letter case matches.
var keyWholeValueExact = []string{
	"metadata",
	"user.metadata",
	"llm.model_name",
	"gen_ai.request.model",
	"gen_ai.response.model",
	"llm.request.model",
	"gen_ai.provider.name",
	"llm.system",
	"gen_ai.system",
	"llm.vendor",
	"llm.provider",
	"gen_ai.operation.name",
	"gen_ai.request.parameters",
	"llm.invocation_parameters",
	"tag.tags",
	"langfuse.trace.tags",
}

// keyWholeValuePrefixes name the attributes an adapter reads a span's model
// name and request parameters from. They are compared with the lower-cased
// key.
var keyWholeValuePrefixes = []string{
	"langfuse.observation.model.",
}

// IsWholeValueKey reports whether the whole value of the attribute named key
// is scanned because a stored column is read from it: the span and end user
// metadata, and the sources of the model, provider, operation name, request
// parameters and tags columns. Such a value is scanned like a content value,
// so the attribute holds what its column holds. The key is matched in any
// letter case.
func IsWholeValueKey(key string) bool {
	lower := keyLower(key)
	for _, name := range keyWholeValueExact {
		if lower == name {
			return true
		}
	}
	for _, prefix := range keyWholeValuePrefixes {
		if strings.HasPrefix(lower, prefix) {
			return true
		}
	}
	return false
}

// keyIdentifierExact holds the whole-value keys that carry a model id or a
// provider name. They are compared with the lower-cased key.
var keyIdentifierExact = map[string]struct{}{
	"llm.model_name":                  {},
	"gen_ai.request.model":            {},
	"gen_ai.response.model":           {},
	"llm.request.model":               {},
	"langfuse.observation.model.name": {},
	"gen_ai.provider.name":            {},
	"llm.system":                      {},
	"gen_ai.system":                   {},
	"llm.vendor":                      {},
	"llm.provider":                    {},
}

// keyIsIdentifier reports whether the attribute named key holds a model id
// or a provider name. Its single-token text leaves skip the phone shape
// matcher (see valueIsIdentifierToken), so the date in a dated model id such
// as o1-2024-12-17 is kept, as the backend keeps it. The key is matched in
// any letter case.
func keyIsIdentifier(key string) bool {
	_, ok := keyIdentifierExact[keyLower(key)]
	return ok
}

// isScrubbedAttributeKey selects the span and resource attributes whose
// values are scanned: content keys and whole-value keys.
func isScrubbedAttributeKey(key string) bool {
	return IsContentKey(key) || IsWholeValueKey(key)
}

// keyLower lower-cases key the way Python's str.lower does for the rules in
// this file. Python maps U+0130 (capital I with dot above) to two code
// points, "i" and U+0307; Go maps it to a plain "i", which could create a
// structural suffix or content substring Python would not see.
func keyLower(key string) string {
	if strings.ContainsRune(key, 'İ') {
		key = strings.ReplaceAll(key, "İ", "i̇")
	}
	return strings.ToLower(key)
}
