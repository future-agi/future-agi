package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// markedBody has a cache mark on each kind of block that can have one, two of them for
// an hour.
const markedBody = `{"model":"MODEL","max_tokens":20,` +
	`"system":[{"type":"text","text":"You help."},{"type":"text","text":"The rules.","cache_control":{"type":"ephemeral","ttl":"1h"}}],` +
	`"tools":[{"name":"look","input_schema":{"type":"object"}},{"name":"find","input_schema":{"type":"object"},"cache_control":{"type":"ephemeral","ttl":"1h"}}],` +
	`"messages":[` +
	`{"role":"user","content":[{"type":"text","text":"A long document.","cache_control":{"type":"ephemeral"}},{"type":"text","text":" What is in it?"}]},` +
	`{"role":"assistant","content":[{"type":"text","text":"I look."},{"type":"tool_use","id":"t1","name":"look","input":{},"cache_control":{"type":"ephemeral"}},{"type":"tool_use","id":"t2","name":"find","input":{}}]},` +
	`{"role":"user","content":[{"type":"tool_result","tool_use_id":"t1","content":"one"},{"type":"tool_result","tool_use_id":"t2","content":"two","cache_control":{"type":"ephemeral"}}]},` +
	`{"role":"assistant","content":"Done."},` +
	`{"role":"user","content":[{"type":"text","text":"And now?"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"iVBORw0KGgo="}}]}]` +
	`,"cache_control":{"type":"ephemeral"}}`

// The marks of a Messages client for the prompt cache reach Claude and Nova on Amazon
// Bedrock at the same places. A provider that has none for them is not sent any, and the
// answer says so.
func TestCacheMarksReachBedrock(t *testing.T) {
	aws := func(url string) (providers.Provider, error) {
		return bedrock.New("aws", config.ProviderConfig{BaseURL: url, AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
	}
	openai := func(url string) (providers.Provider, error) {
		return openaiprov.New("openai", config.ProviderConfig{BaseURL: url, APIKey: "test-key"})
	}
	const mark, hour = `"cache_control":{"type":"ephemeral"}`, `"cache_control":{"type":"ephemeral","ttl":"1h"}`
	const point, hourPoint = `{"cachePoint":{"type":"default"}}`, `{"cachePoint":{"type":"default","ttl":"1h"}}`
	for _, tc := range []struct {
		name, model, answer string
		open                func(string) (providers.Provider, error)
		sent                []string
		marks               int
		drops               string
	}{
		{"Claude, InvokeModel", "anthropic.claude-haiku-4-5-20251001-v1:0", messagesAnswer, aws, []string{
			`"system":[{"type":"text","text":"You help."},{"type":"text","text":"The rules.",` + hour + `}]`,
			`{"name":"find","input_schema":{"type":"object"},` + hour + `}`,
			`[{"type":"text","text":"A long document.",` + mark + `},{"type":"text","text":" What is in it?"}]`,
			`{"type":"tool_use","id":"t1","name":"look","input":{},` + mark + `},{"type":"tool_use","id":"t2","name":"find","input":{}}`,
			`{"type":"tool_result","tool_use_id":"t2","content":[{"type":"text","text":"two"}],` + mark + `}`,
			`"data":"iVBORw0KGgo="},` + mark + `}`,
		}, 6, ""},
		{"Claude, Converse", "us.anthropic.claude-haiku-4-5-20251001-v1:0", converseAnswer, aws, []string{
			`"system":[{"text":"You help."},{"text":"The rules."},` + hourPoint + `]`,
			`{"toolSpec":{"name":"find","inputSchema":{"json":{"type":"object"}}}},` + hourPoint + `]`,
			`"content":[{"text":"A long document."},` + point + `,{"text":" What is in it?"}]`,
			`{"toolUse":{"toolUseId":"t1","name":"look","input":{}}},` + point + `,{"toolUse":{"toolUseId":"t2","name":"find","input":{}}}]`,
			`{"toolResult":{"toolUseId":"t2","content":[{"text":"two"}]}},` + point + `]`,
			`{"image":{"format":"png","source":{"bytes":"iVBORw0KGgo="}}},` + point + `]`,
		}, 6, ""},
		{"a Claude that is not in Amazon's table", "us.anthropic.claude-sonnet-4-20250514-v1:0", converseAnswer, aws, []string{`"system":[{"text":"You help.The rules."}]`}, 0, "cache_control"},
		{"a Nova that is not", "us.amazon.nova-premier-v1:0", converseAnswer, aws, []string{`"system":[{"text":"You help.The rules."}]`}, 0, "cache_control"},
		{"Nova", "us.amazon.nova-pro-v1:0", converseAnswer, aws, []string{`{"text":"The rules."},` + point}, 5, "cache_control"},
		{"another model on Bedrock", "us.meta.llama4-maverick-17b-instruct-v1:0", converseAnswer, aws, []string{`"system":[{"text":"You help.The rules."}]`}, 0, "cache_control"},
		{"OpenAI", "gpt-4o", chatAnswer, openai, []string{`"content":"A long document. What is in it?"`}, 1, "cache_control"},
	} {
		for status, text := range map[int]string{http.StatusForbidden: noCacheHere, http.StatusBadRequest: "malformed input"} {
			t.Run(fmt.Sprintf("%s, a refusal is a %d", tc.name, status), func(t *testing.T) {
				var sent []string
				refuses := false
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					raw, _ := io.ReadAll(r.Body)
					sent = append(sent, string(raw))
					w.Header().Set("Content-Type", "application/json")
					if refuses && (strings.Contains(string(raw), "cachePoint") || strings.Contains(string(raw), "cache_control")) {
						w.WriteHeader(status)
						_, _ = fmt.Fprintf(w, `{"message":%q}`, text)
						return
					}
					_, _ = io.WriteString(w, tc.answer)
				}))
				t.Cleanup(upstream.Close)
				p, err := tc.open(upstream.URL)
				if err != nil {
					t.Fatal(err)
				}
				srv, _ := newCachedResponsesBridgeServer(t)
				srv.registry.RegisterProvider(p.ID(), p, []string{tc.model})
				body := strings.Replace(markedBody, "MODEL", tc.model, 1)
				w := askBridge(srv, "/v1/messages", body)
				if w.Code != http.StatusOK || len(sent) != 1 || w.Header().Get("x-agentcc-translation-drops") != tc.drops {
					t.Fatalf("status %d after %d calls, named %q, want %q: %s", w.Code, len(sent), w.Header().Get("x-agentcc-translation-drops"), tc.drops, w.Body)
				}
				for _, want := range tc.sent {
					if !strings.Contains(sent[0], want) {
						t.Errorf("sent %s\nwant %s", sent[0], want)
					}
				}
				if got := strings.Count(sent[0], "cachePoint") + strings.Count(sent[0], "cache_control"); got != tc.marks {
					t.Errorf("%d marks, want %d: %s", got, tc.marks, sent[0])
				}
				if tc.marks < 2 {
					return
				}
				// A model that has no cache after all gets the request as before.
				refuses, sent = true, nil
				w = askBridge(srv, "/v1/messages", strings.Replace(body, "And now?", "And then?", 1))
				if w.Code != http.StatusOK || len(sent) != 2 || w.Header().Get("x-agentcc-translation-drops") != "cache_control" {
					t.Fatalf("refused: status %d after %d calls, named %q: %s", w.Code, len(sent), w.Header().Get("x-agentcc-translation-drops"), w.Body)
				}
				plain := strings.NewReplacer(`,"cache_control":{"type":"ephemeral","ttl":"1h"}`, "", `,"cache_control":{"type":"ephemeral"}`, "", "And now?", "And before?").Replace(body)
				second := strings.Replace(sent[1], "And then?", "And before?", 1)
				askBridge(srv, "/v1/messages", plain)
				if len(sent) != 3 || second != sent[2] {
					t.Errorf("sent %s\nwant the second as the last", sent)
				}
				// It is remembered: the next request goes out without them at once.
				sent = nil
				w = askBridge(srv, "/v1/messages", strings.Replace(body, "And now?", "And at last?", 1))
				if w.Code != http.StatusOK || len(sent) != 1 || w.Header().Get("x-agentcc-translation-drops") != "cache_control" {
					t.Errorf("after a refusal: status %d after %d calls, named %q", w.Code, len(sent), w.Header().Get("x-agentcc-translation-drops"))
				}
			})
		}
	}
}

// An hour in the cache is dearer than five minutes, so a hold counts it where it is sent
// and nowhere else.
func TestAnHourThatIsNotSentIsNotHeld(t *testing.T) {
	aws, err := bedrock.New("aws", config.ProviderConfig{BaseURL: "http://127.0.0.1:1", AWSRegion: "us-east-1", AWSAccessKeyID: "test-id", AWSSecretAccessKey: "test-secret"})
	if err != nil {
		t.Fatal(err)
	}
	f := newFormsFor(t)
	f.registry.RegisterProvider("aws", aws, nil)
	f.registry.RegisterProvider("own", mustOpenAI(t), nil)
	f.handlers.tellsFirstForm(t.Context(), f.rc)
	for _, tc := range []struct {
		provider, model string
		held            bool
	}{
		{"aws", "anthropic.claude-haiku-4-5-20251001-v1:0", true},
		{"aws", "us.anthropic.claude-sonnet-4-20250514-v1:0", false},
		{"aws", "us.amazon.nova-pro-v1:0", false},
		{"own", "gpt-4o", false},
	} {
		hour := models.CacheMark{End: true, TTL: "1h"}
		f.rc.Model, f.rc.Request = tc.model, &models.ChatCompletionRequest{Model: tc.model, TranslatedFrom: "anthropic",
			Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`), CacheMarks: []models.CacheMark{hour}}},
			Tools:    []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f"}, CacheMark: &hour}}}
		if got := f.rc.FirstForm(tc.provider, tc.model).AsksHourWrite(); got != tc.held {
			t.Errorf("%s at %s: the hour is held = %t", tc.model, tc.provider, got)
		}
		if !f.rc.Request.AsksHourWrite() || f.rc.Request.Tools[0].CacheMark == nil {
			t.Errorf("%s: the request itself has lost its marks", tc.model)
		}
	}
}
