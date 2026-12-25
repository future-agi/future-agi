package server

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The schema that a Messages or a GenAI client wants its answer in reaches a
// provider with another API, in that provider's own field.
func TestAnswerSchemaOfMessagesAndGenAIClientsReachesTheProvider(t *testing.T) {
	const (
		schema   = `{"type":"object","properties":{"reason":{"type":"string"},"city":{"type":"string"}},"required":["reason","city"],"additionalProperties":false}`
		open     = `{"type":"object","properties":{"reason":{"type":"string"},"city":{"type":"string"}},"required":["reason","city"]}`
		native   = `{"type":"OBJECT","properties":{"city":{"type":"STRING"},"reason":{"type":"STRING"}},"required":["reason","city"],"propertyOrdering":["reason","city"]}`
		chat     = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"{}"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
		messages = `{"model":"MODEL","max_tokens":20,"messages":[{"role":"user","content":"where?"}],`
		contents = `{"contents":[{"role":"user","parts":[{"text":"where?"}]}],"generationConfig":{"responseMimeType":"application/json",`
	)
	served := map[string]struct {
		answer, want string
		new          func(config.ProviderConfig) (providers.Provider, error)
	}{
		"openai": {chat, `"response_format":{"type":"json_schema","json_schema":{"name":"response","schema":` + schema + `,"strict":false}}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }},
		"anthropic": {messagesAnswer, `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }},
		"cohere": {cohereAnswer, `"response_format":{"type":"json_object","json_schema":` + schema + `}`,
			func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }},
		"bedrock": {messagesAnswer, `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}`,
			func(c config.ProviderConfig) (providers.Provider, error) {
				c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
				return bedrock.New("bedrock", c)
			}},
		"gemini": {geminiAnswer, `"responseMimeType":"application/json","responseJsonSchema":` + schema,
			func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }},
	}
	// Models that the model database knows to take a schema.
	modelOf := map[string]string{"openai": "gpt-4o", "anthropic": "claude-haiku-4-5", "cohere": "command-a-03-2025", "gemini": "gemini-2.5-flash", "bedrock": "anthropic.claude-haiku-4-5-20251001-v1:0"}
	for _, tc := range []struct{ name, provider, path, body string }{
		{"Messages, open objects, to OpenAI", "openai", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + open + `}}}`},
		{"Messages, open objects, to Bedrock", "bedrock", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + open + `}}}`},
		{"Messages to OpenAI", "openai", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"Messages with the earlier field to OpenAI", "openai", "/v1/messages", messages + `"output_format":{"type":"json_schema","schema":` + schema + `}}`},
		{"Messages to Cohere", "cohere", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"Messages to Gemini", "gemini", "/v1/messages", messages + `"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}}`},
		{"GenAI JSON Schema to OpenAI", "openai", "/v1beta/models/MODEL:generateContent", contents + `"responseJsonSchema":` + schema + `}}`},
		{"GenAI JSON Schema to Claude", "anthropic", "/v1beta/models/MODEL:generateContent", contents + `"response_json_schema":` + schema + `}}`},
		{"GenAI dialect to OpenAI", "openai", "/v1beta/models/MODEL:generateContent", contents + `"responseSchema":` + native + `}}`},
		{"GenAI dialect to Claude", "anthropic", "/v1beta/models/MODEL:generateContent", contents + `"responseSchema":` + native + `}}`},
		{"GenAI dialect to Cohere", "cohere", "/v1beta/models/MODEL:generateContent", contents + `"response_schema":` + native + `}}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent []string
			provider := served[tc.provider]
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = append(sent, string(body))
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, provider.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := provider.new(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider(tc.provider, p, []string{modelOf[tc.provider]})
			path, body := strings.Replace(tc.path, "MODEL", modelOf[tc.provider], 1), strings.Replace(tc.body, "MODEL", modelOf[tc.provider], 1)
			w := postCachedBridge(t, srv, path, body)
			want := provider.want
			if open := strings.Contains(tc.body, open) || strings.Contains(tc.body, native); open && tc.provider != "anthropic" && tc.provider != "bedrock" {
				want = strings.ReplaceAll(want, `,"additionalProperties":false`, "") // only Claude wants it closed
			}
			if len(sent) != 1 || !strings.Contains(sent[0], want) {
				t.Fatalf("sent %s\nwant %s", sent, want)
			}
			if drops := w.Header().Get("x-agentcc-translation-drops"); drops != "" {
				t.Errorf("named as left out: %q", drops)
			}
			// The same question with another schema is another question.
			postCachedBridge(t, srv, path, strings.ReplaceAll(body, "city", "town"))
			if len(sent) != 2 || !strings.Contains(sent[1], strings.ReplaceAll(want, "city", "town")) {
				t.Errorf("the second schema did not reach the provider: %s", sent)
			}
		})
	}
}

// Before the schema was carried over, these requests were answered without it.
// They still are where the model or its API would refuse it, and the answer
// names it.
func TestAnswerSchemaThatWouldBeRefusedIsLeftOutAndNamed(t *testing.T) {
	const (
		plain    = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}`
		limited  = `{"type":"object","properties":{"age":{"type":"integer","minimum":1}},"required":["age"]}`
		list     = `{"type":"array","items":` + plain + `}`
		chat     = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"{}"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
		messages = "/v1/messages"
		genai    = "/v1beta/models/MODEL:generateContent"
		off      = `{"overrides":{"gpt-4o":{"capabilities":{"response_schema":false}}}}`
		on       = `{"overrides":{"own-model":{"capabilities":{"response_schema":true}}}}`
		nova     = "us.amazon.nova-pro-v1:0"
		novaOn   = `{"overrides":{"us.amazon.nova-pro-v1:0":{"capabilities":{"response_schema":true}}}}`
	)
	openai := func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }
	claude := func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }
	command := func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }
	large := `{"type":"object","description":"` + strings.Repeat("x", 1<<20) + `"}`
	google := func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }
	aws := func(c config.ProviderConfig) (providers.Provider, error) {
		c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
		return bedrock.New("bedrock", c)
	}
	for _, tc := range []struct {
		name, model, path, schema, org, answer string
		open                                   func(config.ProviderConfig) (providers.Provider, error)
		sent, drops                            string
	}{
		{"a model that has no schemas", "gpt-4", messages, plain, "", chat, openai, "", "response_schema_unsupported"},
		{"a model that nobody knows", "own-model", messages, plain, "", chat, openai, "", "response_schema_unsupported"},
		{"one that its organization knows", "own-model", messages, plain, on, chat, openai, `"json_schema":{"name":"response","schema":` + plain + `,"strict":false}`, ""},
		{"switched off by the organization", "gpt-4o", messages, plain, off, chat, openai, "", "response_schema_unsupported"},
		{"Gemini client, a model without schemas", "gpt-4", genai, plain, "", chat, openai, `"response_format":{"type":"json_object"}`, "response_schema_unsupported"},
		{"a list at the top, to OpenAI", "gpt-4o", genai, list, "", chat, openai, `"response_format":{"type":"json_object"}`, "response_schema_unsupported"},
		{"a list at the top, to Gemini", "gemini-2.5-flash", messages, list, "", geminiAnswer, google, `"responseSchema":` + list, ""},
		{"open objects are closed for Claude", "claude-haiku-4-5", genai, plain, "", messagesAnswer, claude,
			`"schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"],"additionalProperties":false}`, ""},
		{"limits that Claude refuses", "claude-haiku-4-5", genai, limited, "", messagesAnswer, claude, "", "response_schema_unsupported,response_format"},
		{"limits that Cohere refuses", "command-a-03-2025", messages, limited, "", cohereAnswer, command, "", "response_schema_unsupported"},
		{"larger than anything is read", "gpt-4o", messages, large, "", chat, openai, "", "response_schema_unsupported"},
		{"Messages to Nova", nova, messages, plain, "", converseAnswer, aws, "", "response_schema_unsupported"},
		{"GenAI to Nova", nova, genai, plain, "", converseAnswer, aws, "", "response_schema_unsupported,response_format"},
		{"Nova, when its organization says so", nova, messages, plain, novaOn, converseAnswer, aws, `"outputConfig":{"textFormat":{"type":"json_schema"`, ""},
		{"Claude on Bedrock", "us.anthropic.claude-haiku-4-5-20251001-v1:0", messages, plain, "", converseAnswer, aws, `"outputConfig":{"textFormat":{"type":"json_schema"`, ""},
		{"a Claude from before schemas", "us.anthropic.claude-sonnet-4-20250514-v1:0", messages, plain, "", converseAnswer, aws, "", "response_schema_unsupported"},
		{"limits that OpenAI takes", "gpt-4o", genai, limited, "", chat, openai, `"schema":` + limited, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var sent string
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				body, _ := io.ReadAll(r.Body)
				sent = string(body)
				w.Header().Set("Content-Type", "application/json")
				_, _ = io.WriteString(w, tc.answer)
			}))
			t.Cleanup(upstream.Close)
			p, err := tc.open(config.ProviderConfig{BaseURL: upstream.URL, APIKey: "test-key"})
			if err != nil {
				t.Fatal(err)
			}
			srv, _ := newCachedResponsesBridgeServer(t)
			srv.registry.RegisterProvider(p.ID(), p, []string{tc.model})
			if tc.org != "" {
				var own tenant.ModelDatabaseOrgConfig
				if err := json.Unmarshal([]byte(tc.org), &own); err != nil {
					t.Fatal(err)
				}
				srv.handlers.tenantStore.Set("org-cache", &tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}, ModelDatabase: &own})
			}
			body := `{"model":"` + tc.model + `","max_tokens":20,"messages":[{"role":"user","content":"where?"}],"output_config":{"format":{"type":"json_schema","schema":` + tc.schema + `}}}`
			if tc.path == genai {
				body = `{"contents":[{"role":"user","parts":[{"text":"where?"}]}],"generationConfig":{"responseMimeType":"application/json","responseJsonSchema":` + tc.schema + `}}`
			}
			for _, status := range []string{"miss", "hit_exact"} {
				w := postCachedBridge(t, srv, strings.Replace(tc.path, "MODEL", tc.model, 1), body)
				if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.drops || w.Header().Get("x-agentcc-cache") != status {
					t.Errorf("%s: named %q, want %q", w.Header().Get("x-agentcc-cache"), got, tc.drops)
				}
			}
			if !strings.Contains(sent, tc.sent) || tc.drops != "" && strings.Contains(sent, "schema") {
				t.Errorf("sent %s, want %s", sent, tc.sent)
			}
		})
	}
}

// The model can take schemas, and the API that it is reached by cannot.
func TestAnswerSchemaIsNotSentToAnAPIWithoutSchemas(t *testing.T) {
	for host, want := range map[string]bool{"https://api.deepseek.com": true, "https://api.z.ai/api/paas/v4": true, "https://open.bigmodel.cn/api": true, "https://api.together.xyz": false, "https://deepseek.com.example.invalid": false} {
		srv, _ := newCachedResponsesBridgeServer(t)
		p, err := openaiprov.New("hosted", config.ProviderConfig{BaseURL: host, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		srv.registry.RegisterProvider("hosted", p, []string{"gpt-4o"})
		req := &models.ChatCompletionRequest{Model: "gpt-4o", TranslatedFrom: "anthropic", ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":{"type":"object"}}`)}}
		rc := models.AcquireRequestContext()
		rc.Model, rc.Provider, rc.Request = req.Model, "hosted", req
		srv.handlers.leaveOutWhatTheModelLacks(rc, req, nil)
		if left := req.ResponseFormat == nil; left != want {
			t.Errorf("%s: left out = %v, want %v", host, left, want)
		}
		rc.Release()
	}
}

// A model that is sold through the gateway stands in the model database under
// the name of its provider.
func TestAnswerSchemaGoesToAModelThatIsListedUnderItsProvider(t *testing.T) {
	db := new(atomic.Pointer[modeldb.ModelDB])
	db.Store(modeldb.NewWithExtra(nil, map[string]*modeldb.ModelInfo{
		"sold/vendor/new-model": {ID: "sold/vendor/new-model", Capabilities: modeldb.CapabilityFlags{ResponseSchema: true}},
	}, nil))
	for provider, want := range map[string]bool{"sold": true, "other": false} {
		req := &models.ChatCompletionRequest{Model: "vendor/new-model", TranslatedFrom: "anthropic", ResponseFormat: &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":{"type":"object"}}`)}}
		rc := models.AcquireRequestContext()
		rc.Model, rc.Provider, rc.Request = req.Model, provider, req
		(&Handlers{modelDB: db}).leaveOutWhatTheModelLacks(rc, req, nil)
		if sent := req.ResponseFormat != nil; sent != want {
			t.Errorf("%s: sent = %v, want %v", provider, sent, want)
		}
		rc.Release()
	}
}
