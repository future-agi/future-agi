package piiscrub

import "testing"

func TestIsContentKey(t *testing.T) {
	cases := []struct {
		key  string
		want bool
	}{
		// Content substrings.
		{"fi.input.value", true},
		{"fi.output.value", true},
		{"gen_ai.input.messages", true},
		{"fi.llm.message.content", true},
		{"user.query", true},
		{"fi.completion", true},
		{"input.value", true},
		{"llm.input_messages.0.message.content", true},
		{"gen_ai.prompt", true},
		{"gen_ai.completion", true},
		{"embedding.embeddings.0.embedding.text", true},
		{"material.texture", true},
		{"exception.message", true},
		{"http.response.body", true},
		{"llm.token_count.prompt", true},
		{"http.request.body.size", true},
		{"llm.input_messages.0.message.contents.0.message_content.text", true},
		{"llm.output_messages.0.message.tool_calls.0.tool_call.id", true},

		// Structural suffixes win over content substrings.
		{"gen_ai.request.model", false},
		{"fi.span.kind", false},
		{"gen_ai.response.finish_reason", false},
		{"fi.tool_call_id", false},
		{"llm.input_messages.0.message.role", false},
		{"llm.output_messages.0.message.tool_call_id", false},
		{"message.name", false},
		{"llm.input_messages.0.message.name", false},
		{"llm.output_messages.0.message.finish_reason", false},
		{"llm.input_messages.0.message.contents.0.message_content.type", false},
		{"llm.prompt.model", false},
		{"message.status", false},
		{"message.kind", false},
		{"gen_ai.prompt.0.role", false},
		{"llm.prompt.embedding.model", false},

		// No content substring.
		{"input.mime_type", false},
		{"llm.model_name", false},
		{"service.name", false},
		{"openinference.span.kind", false},
		{"user.id", false},
		{"session.id", false},
		{"user.metadata", false},
		{"User.Metadata.Contact.Name", true},
		{"user.metadata_extra", false},
		{"fi.project_id", false},
		{"", false},

		// Tool-call arguments are content under any prefix; the name is not.
		{"llm.output_messages.0.message.tool_calls.0.tool_call.function.arguments", true},
		{"llm.output_messages.0.message.tool_calls.0.tool_call.function.name", false},
		{"gen_ai.completion.0.tool_calls.0.function.arguments", true},
		{"gen_ai.completion.0.tool_calls.0.function.name", false},
		{"llm.tool_calls.0.function.arguments", true},
		{"llm.tool_calls.0.function.name", false},
		{"conversation.transcript.3.tool_calls.0.tool_call.function.arguments", true},
		{"conversation.transcript.3.tool_calls.0.tool_call.function.name", false},

		// Exact names, and only whole names.
		{"fi.llm.input", true},
		{"fi.llm.output", true},
		{"raw.input", true},
		{"raw.output", true},
		{"query", true},
		{"response", true},
		{"gen_ai.tool.call.arguments", true},
		{"gen_ai.tool.call.result", true},
		{"gen_ai.system_instructions", true},
		{"fi.llm.input_messages", true}, // "message"
		{"raw.input_tokens", false},
		{"fi.llm.output_tokens", false},
		{"query.name", false},

		// Converter input and output keys.
		{"span.input", true},
		{"span.output", true},
		{"Span.Input", true},
		{"span.input.name", false},

		// Mixed case: matched on the lower-cased key.
		{"Input.Value", true},
		{"LLM.Input_Messages.0.Message.Content", true},
		{"LLM.Input_Messages.0.Message.ROLE", false},

		// Adapter keys are content by prefix, case-sensitive, whatever the
		// suffix.
		{"traceloop.entity.input", true},
		{"traceloop.entity.output", true},
		{"traceloop.association.properties", true},
		{"traceloop.association.properties.customer.name", true},
		{"traceloop.entity.input.role", true},
		{"langfuse.observation.input", true},
		{"langfuse.observation.output", true},
		{"langfuse.observation.metadata", true},
		{"langfuse.observation.metadata.type", true},
		{"langfuse.trace.input", true},
		{"langfuse.trace.output", true},
		{"langfuse.trace.metadata", true},
		{"langfuse.trace.metadata.user.name", true},
		{"Traceloop.Entity.Input", false},
		{"LANGFUSE.TRACE.METADATA", false},
		{"traceloop.entity.name", false},

		// U+0130 lower-cases to "i" and U+0307 as in Python, so it never
		// forms an ASCII rule.
		{"İNPUT.VALUE", false},
		{"foo.message.kİnd", true},
		{"İnput.value.extra", false},
	}
	for _, tc := range cases {
		if got := IsContentKey(tc.key); got != tc.want {
			t.Errorf("IsContentKey(%q) = %v, want %v", tc.key, got, tc.want)
		}
	}
}

func TestIsContentKeyMixedCaseExactNames(t *testing.T) {
	for _, key := range []string{
		"Query",
		"RESPONSE",
		"RAW.INPUT",
		"Raw.Output",
		"FI.LLM.INPUT",
		"Fi.Llm.Output",
		"GEN_AI.TOOL.CALL.ARGUMENTS",
		"Gen_AI.Tool.Call.Result",
		"GEN_AI.System_Instructions",
		"Gen_AI.Choice",
		"Gen_AI.Tool.Description",
		"Gen_AI.Tool.Definitions",
		"Gen_AI.Agent.Description",
		"Gen_AI.Audio.Transcript",
		"Gen_AI.Voice.Transcript",
		"Gen_AI.Voice.Summary",
		"Gen_AI.Voice.From_Number",
		"Gen_AI.Voice.To_Number",
		"Gen_AI.Retrieval.Query",
		"Gen_AI.Retrieval.Documents",
		"Gen_AI.Reranker.Query",
		"Gen_AI.Reranker.Input_Documents",
		"Gen_AI.Reranker.Output_Documents",
		"Gen_AI.Computer_Use.Text",
		"Gen_AI.Computer_Use.Result",
		"Gen_AI.Evaluation.Explanation",
		"Gen_AI.Guardrail.Result",
		"Gen_AI.Guardrail.Modified_Output",
		"LLM.Tools",
		"Audio.Transcript",
		"Retrieval.Documents",
		"Reranker.Query",
		"Reranker.Input_Documents",
		"Reranker.Output_Documents",
	} {
		if !IsContentKey(key) {
			t.Errorf("IsContentKey(%q) = false, want true", key)
		}
	}
}

func TestKeyContentExactNamesAreLowerCase(t *testing.T) {
	for key := range keyContentExact {
		if keyLower(key) != key {
			t.Errorf("exact content name %q is not lower case", key)
		}
	}
	for key := range keyConverterInputOutput {
		if keyLower(key) != key {
			t.Errorf("converter content name %q is not lower case", key)
		}
	}
}

func TestIsWholeValueKey(t *testing.T) {
	cases := []struct {
		key  string
		want bool
	}{
		// Span and end user metadata.
		{"metadata", true},
		{"user.metadata", true},
		{"Metadata", true},
		{"USER.METADATA", true},

		// Model sources.
		{"llm.model_name", true},
		{"gen_ai.request.model", true},
		{"gen_ai.response.model", true},
		{"llm.request.model", true},
		{"LLM.Model_Name", true},

		// Provider sources.
		{"gen_ai.provider.name", true},
		{"llm.system", true},
		{"gen_ai.system", true},
		{"llm.vendor", true},
		{"llm.provider", true},
		{"GEN_AI.PROVIDER.NAME", true},

		// Operation name, request parameters and tags.
		{"gen_ai.operation.name", true},
		{"gen_ai.request.parameters", true},
		{"llm.invocation_parameters", true},
		{"tag.tags", true},
		{"Tag.Tags", true},
		{"langfuse.trace.tags", true},
		{"Langfuse.Trace.Tags", true},

		// Adapter model keys, by prefix, in any letter case.
		{"langfuse.observation.model.name", true},
		{"langfuse.observation.model.parameters", true},
		{"Langfuse.Observation.Model.Name", true},
		{"LANGFUSE.OBSERVATION.MODEL.PARAMETERS", true},
		{"langfuse.observation.model.", true},

		// Only whole names, and only the listed prefix.
		{"llm.prompt.model", false},
		{"llm.invocation_parameters.temperature", false},
		{"gen_ai.request.model.version", false},
		{"llm.model_name.raw", false},
		{"span.metadata", false},
		{"metadata.customer", false},
		{"user.metadata.plan", false},
		{"tag.tags.0", false},
		{"tags", false},
		{"langfuse.trace.tags.0", false},
		{"langfuse.trace.tag", false},
		{"langfuse.observation.modelx", false},
		{"langfuse.observation.model", false},
		{"langfuse.trace.model.name", false},
		{"x.langfuse.observation.model.name", false},
		{"gen_ai.request.temperature", false},
		{"service.name", false},
		{"user.id", false},
		{"", false},

		// U+0130 lower-cases to "i" and U+0307 as in Python, so it never
		// forms one of these names.
		{"LLM.SYSTEM", true},
		{"LLM.SYSTEMİ", false},
		{"gen_ai.operatİon.name", false},
	}
	for _, tc := range cases {
		if got := IsWholeValueKey(tc.key); got != tc.want {
			t.Errorf("IsWholeValueKey(%q) = %v, want %v", tc.key, got, tc.want)
		}
	}
}

func TestWholeValueKeysAreNotContentKeys(t *testing.T) {
	for _, key := range keyWholeValueExact {
		if IsContentKey(key) {
			t.Errorf("whole-value name %q is also a content key", key)
		}
		if !isScrubbedAttributeKey(key) {
			t.Errorf("whole-value name %q is not selected for the attribute walk", key)
		}
	}
	for _, key := range []string{"input.value", "gen_ai.choice", "langfuse.observation.input"} {
		if !isScrubbedAttributeKey(key) {
			t.Errorf("content key %q is not selected for the attribute walk", key)
		}
	}
	for _, key := range []string{"llm.prompt.model", "service.name", "user.id"} {
		if isScrubbedAttributeKey(key) {
			t.Errorf("key %q is selected for the attribute walk", key)
		}
	}
}

func TestKeyWholeValueNamesAreLowerCase(t *testing.T) {
	if len(keyWholeValueExact) != 16 {
		t.Fatalf("whole-value names = %d, want the 2 metadata and 14 column-source names", len(keyWholeValueExact))
	}
	seen := make(map[string]bool, len(keyWholeValueExact))
	for _, key := range keyWholeValueExact {
		if keyLower(key) != key {
			t.Errorf("whole-value name %q is not lower case", key)
		}
		if seen[key] {
			t.Errorf("whole-value name %q is listed twice", key)
		}
		seen[key] = true
	}
	for _, prefix := range keyWholeValuePrefixes {
		if keyLower(prefix) != prefix {
			t.Errorf("whole-value prefix %q is not lower case", prefix)
		}
	}
}

func TestKeyLower(t *testing.T) {
	cases := map[string]string{
		"Input.Value":     "input.value",
		"İNPUT":           "i̇nput",
		"KKind":           "kkind", // Kelvin sign lower-cases to "k" in both
		"plain.lower.key": "plain.lower.key",
	}
	for in, want := range cases {
		if got := keyLower(in); got != want {
			t.Errorf("keyLower(%q) = %q, want %q", in, got, want)
		}
	}
}
