package models_test

import (
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"
)

// toolCallReaders is every file that reads or writes the tool calls of a message or
// of a stream, with what it does with a call of a custom tool. Such a call has its
// name and its input where a function call has its name and its arguments
// (ToolTypeCustom), so a reader sees it without doing anything. But the input is free
// text: code that expects JSON there would lose it, and code that writes a call in
// the form of a provider would send it as a function's.
//
// A file that is new here needs a line, and a test with a custom call that holds
// something the file has to catch, to count or to send.
var toolCallReaders = map[string]string{
	// The calls themselves.
	"internal/models/cache_marks.go":    "counts them: a mark stands on a block of a Messages client, whose own tools are functions",
	"internal/models/custom_tool.go":    "the form on the wire",
	"internal/models/file_link.go":      "whether there is one, custom or not: a file_url beside it is named as left out",
	"internal/models/function_calls.go": "lists them with the others",
	"internal/models/request.go":        "the type",
	"internal/models/response.go":       "the type; HasCalls only",

	// Checks, policies and what they rewrite. Free text is one text.
	"internal/guardrails/isolate.go":                "copies",
	"internal/guardrails/key_policies.go":           "compares the texts",
	"internal/guardrails/mcpsec/mcpsec.go":          "reads the name and the text",
	"internal/guardrails/pii/pii.go":                "reads and rewrites the text",
	"internal/guardrails/requesttext.go":            "reads and rewrites the text",
	"internal/guardrails/rewrite_message.go":        "reads and rewrites the text",
	"internal/guardrails/secrets/places.go":         "reads the name",
	"internal/guardrails/secrets/secrets.go":        "reads the name and the text",
	"internal/guardrails/stream_checker.go":         "puts the parts together; sends on the text as the checks rewrote it",
	"internal/guardrails/toolperm/toolperm.go":      "reads the name",
	"internal/guardrails/validation/validation.go":  "reads the text",
	"internal/requestview/apply.go":                 "calls of the other APIs, custom ones as functions with free text",
	"internal/requestview/view.go":                  "calls of the other APIs, custom ones as functions with free text",
	"internal/routing/eligibility/rules_catalog.go": "ids and signatures only",

	// Streams, the log, traces, counts.
	"internal/billing/usage_estimate.go":             "counts the name and the text",
	"internal/models/generation_evidence.go":         "whether a chunk has a part of one",
	"internal/plugins/budget/cap_quote.go":           "whether there is one",
	"internal/plugins/logging/body_limit.go":         "counts the name and the text",
	"internal/plugins/logging/record.go":             "masks the name and the text",
	"internal/plugins/otel/bodies.go":                "masks the text",
	"internal/routing/outcomes/classify.go":          "whether there is one",
	"internal/server/added_parts.go":                 "whether there is one",
	"internal/server/chat_stream.go":                 "counts the bytes",
	"internal/server/handlers_inspection.go":         "whether there is one",
	"internal/server/hook_toolcall.go":               "passes them on: the hook does nothing yet",
	"internal/server/managed_stream_start.go":        "whether there is one",
	"internal/server/native_stream_events.go":        "reads the calls of a native stream, custom ones too",
	"internal/server/stream_capture.go":              "puts the parts together; parts of two forms are refused",
	"internal/server/stream_ttft.go":                 "whether there is one",
	"internal/tokenizer/tokenizer.go":                "counts the name and the text",
	"internal/translation/anthropic/server_tools.go": "reads the name; the calls are a Messages client's, whose own tools are functions",

	// Providers with OpenAI's form of chat completions send them as they are.
	"internal/providers/azure/azure.go":             "whether there is one",
	"internal/providers/common/chat_request.go":     "copies",
	"internal/providers/common/stream_end.go":       "whether there is one",
	"internal/providers/common/tool_policy.go":      "refuses them for a provider without custom tools",
	"internal/providers/openai/openai.go":           "whether there is one",
	"internal/providers/openai/reasoning_back.go":   "whether there is one",
	"internal/providers/openai/responses_chat.go":   "carries them over the Responses API, both ways",
	"internal/providers/openai/responses_answer.go": "reads the calls of the Responses API, custom ones too",
	"internal/accountpool/codex_upstream.go":        "sends them in the form of the Responses API",

	// Providers without custom tools: a request with a call of one is refused before
	// (common.RefuseCustomCalls), so there are none to read.
	"internal/providers/anthropic/stream.go":          "refused before",
	"internal/providers/anthropic/translate.go":       "refused before",
	"internal/providers/bedrock/converse.go":          "refused before",
	"internal/providers/bedrock/converse_no_tools.go": "refused before; reads the function calls as blocks",
	"internal/providers/bedrock/stream.go":            "refused before",
	"internal/providers/bedrock/translate.go":         "refused before",
	"internal/providers/cohere/stream.go":             "none to read",
	"internal/providers/common/call_inputs.go":        "writes {} for the calls of a function; the adapters that use it read no others",
	"internal/providers/cohere/translate.go":          "sent as the call of a function, with the text as its arguments",
	"internal/providers/gemini/stream.go":             "refused before",
	"internal/providers/gemini/translate.go":          "refused before",

	// Clients of APIs that cannot offer a custom tool, so no model calls one for them.
	"internal/translation/anthropic/stream.go":         "none to write",
	"internal/translation/anthropic/stream_tools.go":   "none to write",
	"internal/translation/anthropic/to_anthropic.go":   "none to write",
	"internal/translation/anthropic/to_openai.go":      "none to read",
	"internal/translation/anthropic/tool_input.go":     "none to write",
	"internal/translation/anthropic/tool_names.go":     "none to read; shortens the name only, a text stays as it is",
	"internal/server/google_cut_call.go":               "none to read",
	"internal/translation/gemini/stream.go":            "none to write",
	"internal/translation/gemini/to_gemini.go":         "none to write",
	"internal/translation/gemini/to_openai.go":         "none to read",
	"internal/translation/responses/from_canonical.go": "none to write; non-function tools are refused on request",
	"internal/translation/responses/stream.go":         "none to write; non-function tools are refused on request",
	"internal/translation/responses/to_canonical.go":   "refuses non-function tools and custom_tool_call items; none to read",

	"internal/testutil/policystream/fixture.go": "a test's provider",
}

var readsToolCalls = regexp.MustCompile(`\.ToolCalls\b|\bToolCallDelta\b|\bFunctionCalls\(|\.HasCalls\(|\.CallBytes\(|\.CloneCalls\(|\bmodels\.ToolCall\b`)

// mentions that are something else: a guard's counters, a price.
var notToolCalls = regexp.MustCompile(`(rc|cp|v2|Guardrails|tc)\.ToolCalls\b|\bToolCallsBlocked\b`)

func TestEveryReaderOfToolCallsIsListed(t *testing.T) {
	root := filepath.Join("..", "..")
	found := map[string]bool{}
	for _, dir := range []string{"internal", filepath.Join("cmd", "agentcc")} {
		err := filepath.WalkDir(filepath.Join(root, dir), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
				return err
			}
			source, err := os.ReadFile(path)
			if err != nil {
				return err
			}
			if !readsToolCalls.Match(source) {
				return nil // most files: no need to look at their lines
			}
			for line := range strings.Lines(string(source)) {
				code, _, _ := strings.Cut(line, "//")
				if readsToolCalls.MatchString(notToolCalls.ReplaceAllString(code, "")) {
					name, err := filepath.Rel(root, path)
					found[filepath.ToSlash(name)] = true
					return err
				}
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	var names []string
	for name := range found {
		names = append(names, name)
	}
	sort.Strings(names)
	for _, name := range names {
		if toolCallReaders[name] == "" {
			t.Errorf("%s reads tool calls and is not in toolCallReaders. A call of a custom tool has free text, not JSON, as its Arguments: say there what the file does with it, and test it with one", name)
		}
	}
	for name := range toolCallReaders {
		if !found[name] {
			t.Errorf("%s is in toolCallReaders and reads no tool calls", name)
		}
	}
}
