package translation_test

import (
	"encoding/json"
	"maps"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/translation/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/translation/gemini"
)

// A field of a request either reaches the translated request, and with it the
// key of the response cache, or it is named as left out. A field that does
// neither gives its caller the cached answer to another question without a word.
// The lists are the fields that the two APIs publish; a field that a translator
// begins to read has to be entered here too.
func TestEveryRequestFieldIsSentOrNamed(t *testing.T) {
	type field struct {
		value string
		// reason says why a field is neither sent nor named.
		reason string
	}
	const (
		routing = "the gateway reads it itself"
		label   = "names the caller, changes no answer"
		how     = "how the answer is sent"
	)
	for _, form := range []struct {
		name, base string
		translate  func([]byte) (*models.ChatCompletionRequest, []string, error)
		known      map[string]struct{}
		fields     map[string]field
	}{
		{
			name: "messages", base: `{"model":"m","max_tokens":9,"tools":[{"name":"f","input_schema":{"type":"object"}}],"messages":[{"role":"user","content":"hi"}]}`,
			translate: anthropic.New().RequestToCanonical, known: anthropic.KnownRequestFields(),
			fields: map[string]field{
				"model": {value: `"other"`}, "messages": {value: `[{"role":"user","content":"other"}]`}, "max_tokens": {value: `8`},
				"system": {value: `"be brief"`}, "tools": {value: `[]`}, "tool_choice": {value: `{"type":"any"}`},
				"temperature": {value: `0.5`}, "top_p": {value: `0.5`}, "top_k": {value: `5`}, "stop_sequences": {value: `["x"]`},
				"thinking":             {value: `{"type":"enabled","budget_tokens":1024}`},
				"output_config.format": {value: `{"type":"json_schema","schema":{"type":"object"}}`},
				"output_format":        {value: `{"type":"json_schema","schema":{"type":"object"}}`},
				"output_config.effort": {value: `"low"`, reason: "sent to Gemini 4, not named for the others yet"},
				"billing_policy":       {value: `{"type":"x"}`}, "cache_control": {value: `{"type":"ephemeral"}`, reason: "a mark for the provider's prompt cache, changes no answer; the route names it"}, "compaction": {value: `{"type":"x"}`},
				"container": {value: `"c"`}, "context_management": {value: `{"edits":[{"type":"x"}]}`}, "diagnostics": {value: `{"x":1}`},
				"fallback_credit_token": {value: `"t"`}, "inference_geo": {value: `"us"`}, "mcp_servers": {value: `[{"type":"url"}]`},
				"resumption": {value: `{"type":"enabled"}`}, "server_timeout_minutes": {value: `20`}, "service_tier": {value: `"standard_only"`},
				"speed": {value: `"fast"`}, "thread": {value: `{"type":"create"}`},
				"fallbacks": {value: `"default"`, reason: routing},
				"metadata":  {value: `{"user_id":"u"}`, reason: label},
				"stream":    {value: `true`, reason: how},
			},
		},
		{
			name: "gemini", base: `{"tools":[{"functionDeclarations":[{"name":"f"}]}],"generationConfig":{"responseMimeType":"application/json"},"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`,
			translate: gemini.New().RequestToCanonical, known: gemini.KnownRequestFields(),
			fields: map[string]field{
				"contents": {value: `[{"role":"user","parts":[{"text":"other"}]}]`}, "systemInstruction": {value: `{"parts":[{"text":"be brief"}]}`},
				"tools": {value: `[]`}, "toolConfig": {value: `{"functionCallingConfig":{"mode":"ANY"}}`},
				"safetySettings": {value: `[{"category":"c","threshold":"t"}]`}, "cachedContent": {value: `"c"`}, "labels": {value: `{"a":"b"}`},
				"serviceTier": {value: `"priority"`}, "cacheControl": {value: `{"ttl":"60s"}`}, "modelArmorConfig": {value: `{"promptTemplateName":"p"}`},
				"outputConfig": {value: `{"x":1}`}, "continuationToken": {value: `"YQ=="`},
				"model":                        {value: `"other"`, reason: "the model is the one in the path"},
				"store":                        {value: `true`, reason: "whether Google keeps the exchange"},
				"generationConfig.temperature": {value: `0.5`}, "generationConfig.topP": {value: `0.5`}, "generationConfig.topK": {value: `5`},
				"generationConfig.maxOutputTokens": {value: `9`}, "generationConfig.candidateCount": {value: `2`}, "generationConfig.stopSequences": {value: `["x"]`},
				"generationConfig.responseMimeType": {value: `"text/plain"`}, "generationConfig.responseSchema": {value: `{"type":"OBJECT"}`},
				"generationConfig.responseJsonSchema": {value: `{"type":"object"}`}, "generationConfig.responseModalities": {value: `["TEXT"]`},
				"generationConfig.responseFormat": {value: `{"text":{"mimeType":"APPLICATION_JSON"}}`}, "generationConfig.thinkingConfig": {value: `{"thinkingLevel":"low"}`},
				"generationConfig.seed": {value: `0`}, "generationConfig.presencePenalty": {value: `0.5`}, "generationConfig.frequencyPenalty": {value: `0.5`},
				"generationConfig.responseLogprobs": {value: `true`}, "generationConfig.logprobs": {value: `2`}, "generationConfig.mediaResolution": {value: `"MEDIA_RESOLUTION_LOW"`},
				"generationConfig.speechConfig": {value: `{"languageCode":"de-DE"}`}, "generationConfig.imageConfig": {value: `{"aspectRatio":"1:1"}`},
				"generationConfig.audioTimestamp": {value: `true`}, "generationConfig.audioTranscriptionConfig": {value: `{"x":1}`},
				"generationConfig.translationConfig": {value: `{"x":1}`}, "generationConfig.enableAffectiveDialog": {value: `true`},
				"generationConfig.enableEnhancedCivicAnswers": {value: `true`}, "generationConfig.routingConfig": {value: `{"x":1}`}, "generationConfig.modelConfig": {value: `{"x":1}`},
			},
		},
	} {
		t.Run(form.name, func(t *testing.T) {
			read := func(body string) (string, []string) {
				req, drops, err := form.translate([]byte(body))
				if err != nil {
					t.Fatalf("%s: %v", body, err)
				}
				return cacheplugin.BuildCacheKey("org", "default", req), drops
			}
			baseKey, baseDrops := read(form.base)
			for _, name := range slices.Sorted(maps.Keys(form.fields)) {
				key, drops := read(withField(t, form.base, name, form.fields[name].value))
				told := key != baseKey || !slices.Equal(drops, baseDrops)
				if reason := form.fields[name].reason; told == (reason != "") {
					t.Errorf("%s: sent or named = %v, reason for neither = %q", name, told, reason)
				}
			}
			for name := range form.known {
				if strings.Contains(name, "_") && form.name == "gemini" {
					continue // the protobuf spelling of a field that is listed
				}
				if !slices.ContainsFunc(slices.Collect(maps.Keys(form.fields)), func(listed string) bool {
					return listed == name || strings.HasPrefix(listed, name+".")
				}) {
					t.Errorf("%s is read and not listed: say here whether it is sent or named", name)
				}
			}
		})
	}
}

func withField(t *testing.T, base, name, value string) string {
	t.Helper()
	var request map[string]json.RawMessage
	if err := json.Unmarshal([]byte(base), &request); err != nil {
		t.Fatal(err)
	}
	outer, inner, nested := strings.Cut(name, ".")
	if nested {
		object := map[string]json.RawMessage{}
		if raw := request[outer]; raw != nil {
			if err := json.Unmarshal(raw, &object); err != nil {
				t.Fatal(err)
			}
		}
		object[inner] = json.RawMessage(value)
		request[outer], _ = json.Marshal(object)
	} else {
		request[outer] = json.RawMessage(value)
	}
	body, err := json.Marshal(request)
	if err != nil {
		t.Fatal(err)
	}
	return string(body)
}
