package server

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	openaiprov "github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refusingSchemas answers like a provider that takes no schema at all, whatever its
// pages say: 400 to a request with one, and answer or stream to any other.
type refusingSchemas struct {
	server  *httptest.Server
	status  atomic.Int32
	takes   atomic.Bool // schemas after all
	refuses func(body string) bool
	bodies  chan string
}

// newSchemaBridge is newCachedResponsesBridgeServer for stand-ins whose pages say that
// they take schemas: their address does not.
func newSchemaBridge(t *testing.T) *Server {
	srv, _ := newCachedResponsesBridgeServer(t)
	srv.handlers.schemas.documented = func(providers.Provider) bool { return true }
	return srv
}

func newRefusingSchemas(t *testing.T, answer, stream string) *refusingSchemas {
	return newRefusing(t, answer, stream, func(body string) bool {
		return strings.Contains(body, "Schema") || strings.Contains(body, "json_schema")
	})
}

// newRefusing is a provider that refuses what refuses says.
func newRefusing(t *testing.T, answer, stream string, refuses func(body string) bool) *refusingSchemas {
	r := &refusingSchemas{bodies: make(chan string, 100), refuses: refuses}
	r.status.Store(http.StatusBadRequest)
	r.server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		body, _ := io.ReadAll(req.Body)
		r.bodies <- string(body)
		w.Header().Set("Content-Type", "application/json")
		if !r.takes.Load() && r.refuses(string(body)) {
			w.WriteHeader(int(r.status.Load()))
			_, _ = io.WriteString(w, `{"error":{"message":"I take no schema","type":"invalid_request_error","code":400,"status":"INVALID_ARGUMENT"},"message":"I take no schema"}`)
			return
		}
		if stream != "" && (strings.Contains(string(body), `"stream":true`) || strings.Contains(req.URL.Path, "stream")) {
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, stream)
			return
		}
		_, _ = io.WriteString(w, answer)
	}))
	t.Cleanup(r.server.Close)
	return r
}

func (r *refusingSchemas) sent() []string {
	var bodies []string
	for {
		select {
		case body := <-r.bodies:
			bodies = append(bodies, body)
		default:
			return bodies
		}
	}
}

const (
	chatAnswer   = `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`
	chatStream   = "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"ok\"}}]}\n\ndata: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":1,\"completion_tokens\":1,\"total_tokens\":2}}\n\ndata: [DONE]\n\n"
	geminiStream = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"ok\"}]},\"finishReason\":\"STOP\"}],\"usageMetadata\":{\"promptTokenCount\":1,\"candidatesTokenCount\":1,\"totalTokenCount\":2}}\n\n"
	claudeStream = "event: message_start\ndata: {\"type\":\"message_start\",\"message\":{\"id\":\"m\",\"type\":\"message\",\"role\":\"assistant\",\"model\":\"m\",\"content\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":0}}}\n\nevent: content_block_start\ndata: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\nevent: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\nevent: content_block_stop\ndata: {\"type\":\"content_block_stop\",\"index\":0}\n\nevent: message_delta\ndata: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":1}}\n\nevent: message_stop\ndata: {\"type\":\"message_stop\"}\n\n"
)

// What the gateway adds to a request is never the reason that it fails: a provider
// that refuses every schema answers each of them all the same, on the second call
// of the same attempt, in the form in which the gateway sent it before.
func TestARefusedSchemaDoesNotFailTheRequest(t *testing.T) {
	const (
		schema = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}`
		native = `{"type":"OBJECT","properties":{"city":{"type":"STRING"}},"propertyOrdering":["city"]}`
	)
	messages := func(stream bool) string {
		body := `{"model":"MODEL","max_tokens":20,"messages":[{"role":"user","content":"where?"}],"output_config":{"format":{"type":"json_schema","schema":` + schema + `}}`
		if stream {
			body += `,"stream":true`
		}
		return body + `}`
	}
	contents := `{"contents":[{"role":"user","parts":[{"text":"where?"}]}],"generationConfig":{"responseMimeType":"application/json","responseJsonSchema":` + schema + `}}`
	for _, tc := range []struct {
		name, model, answer, stream string
		open                        func(config.ProviderConfig) (providers.Provider, error)
	}{
		{"openai", "gpt-4o", chatAnswer, chatStream, func(c config.ProviderConfig) (providers.Provider, error) { return openaiprov.New("openai", c) }},
		{"anthropic", "claude-haiku-4-5", messagesAnswer, claudeStream, func(c config.ProviderConfig) (providers.Provider, error) { return anthropic.New("anthropic", c) }},
		{"gemini", "gemini-3.5-flash", geminiAnswer, geminiStream, func(c config.ProviderConfig) (providers.Provider, error) { return gemini.New("gemini", c) }},
		{"cohere", "command-a-03-2025", cohereAnswer, "", func(c config.ProviderConfig) (providers.Provider, error) { return cohere.New("cohere", c) }},
		{"converse", "us.anthropic.claude-haiku-4-5-20251001-v1:0", converseAnswer, "", func(c config.ProviderConfig) (providers.Provider, error) {
			c.AWSRegion, c.AWSAccessKeyID, c.AWSSecretAccessKey = "us-east-1", "test-id", "test-secret"
			return bedrock.New("bedrock", c)
		}},
	} {
		for _, way := range []struct{ client, path, body, before string }{
			{"Messages", "/v1/messages", messages(false), ""},
			{"Messages stream", "/v1/messages", messages(true), ""},
			{"GenAI", "/v1beta/models/MODEL:generateContent", contents, "json"},
			{"GenAI stream", "/v1beta/models/MODEL:streamGenerateContent?alt=sse", contents, "json"},
			{"GenAI dialect", "/v1beta/models/MODEL:generateContent", strings.Replace(contents, `"responseJsonSchema":`+schema, `"responseSchema":`+native, 1), "refused before too"},
		} {
			streamed := strings.Contains(way.client, "stream")
			if streamed && tc.stream == "" || strings.HasPrefix(way.client, "GenAI") && tc.name == "gemini" || way.client == "Messages" && tc.name == "anthropic" || way.client == "Messages stream" && tc.name == "anthropic" {
				continue // no stream in this stand-in, or the client's own API
			}
			t.Run(tc.name+", "+way.client, func(t *testing.T) {
				upstream := newRefusingSchemas(t, tc.answer, tc.stream)
				p, err := tc.open(config.ProviderConfig{BaseURL: upstream.server.URL, APIKey: "test-key"})
				if err != nil {
					t.Fatal(err)
				}
				srv := newSchemaBridge(t)
				srv.registry.RegisterProvider(p.ID(), p, []string{tc.model})
				path, body := strings.Replace(way.path, "MODEL", tc.model, 1), strings.Replace(way.body, "MODEL", tc.model, 1)
				w := askBridge(srv, path, body)
				sent := upstream.sent()
				if way.before == "refused before too" {
					// Gemini's own dialect was sent as it came. Cohere never got it.
					if refused := w.Code != http.StatusOK; refused != (tc.name != "cohere") || refused && (len(sent) != 2 || !strings.Contains(sent[1], `OBJECT`)) {
						t.Fatalf("status %d after %q", w.Code, sent)
					}
					return
				}
				if w.Code != http.StatusOK || len(sent) != 2 || !strings.Contains(w.Body.String(), "ok") {
					t.Fatalf("status %d after %d calls: %s\n%s", w.Code, len(sent), w.Body, sent)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); !strings.HasPrefix(got, "response_schema_unsupported") {
					t.Errorf("named %q", got)
				}
				if !streamed {
					hit := postCachedBridge(t, srv, path, body)
					if hit.Header().Get("x-agentcc-cache") != "hit_exact" || hit.Header().Get("x-agentcc-translation-drops") != w.Header().Get("x-agentcc-translation-drops") {
						t.Errorf("the cached answer names %q, the first one %q", hit.Header().Get("x-agentcc-translation-drops"), w.Header().Get("x-agentcc-translation-drops"))
					}
				}
				// The next question does not ask with a schema first.
				postCachedBridge(t, srv, path, strings.Replace(body, "where?", "and now?", 1))
				if again := upstream.sent(); len(again) != 1 {
					t.Errorf("%d calls for the next question", len(again))
				}
			})
		}
	}
}

// askBridge is postCachedBridge for a request that may be refused.
func askBridge(srv *Server, path, body string) *httptest.ResponseRecorder {
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, bridgeRequest(path, body))
	return w
}

func bridgeRequest(path, body string) *http.Request {
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	req.Header.Set("Authorization", "Bearer "+cachedBridgeKey)
	return req
}

// Each attempt decides from the client's own request. What the first model got or
// did not get says nothing about its fallback.
func TestAFallbackDecidesAnewWhatIsAdded(t *testing.T) {
	const schema = `{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}`
	for _, tc := range []struct {
		name, first, second string
		refuses             bool // the second model takes no schema
		calls               int
		sent                bool
		drops               string
	}{
		{"both take one", "gpt-4.1", "gpt-4o", false, 1, true, ""},
		{"the second refuses it", "gpt-4.1", "gpt-4o", true, 2, false, "response_schema_unsupported"},
		{"only the first is known to take one", "gpt-4.1", "own-model", true, 1, false, "response_schema_unsupported"},
		{"only the second is known to take one", "gpt-4", "gpt-4o", false, 1, true, ""},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(tc.name, func(t *testing.T) {
				down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
					w.Header().Set("Content-Type", "application/json")
					w.WriteHeader(http.StatusServiceUnavailable)
					_, _ = io.WriteString(w, `{"error":{"message":"down"}}`)
				}))
				t.Cleanup(down.Close)
				upstream := newRefusingSchemas(t, chatAnswer, chatStream)
				if !tc.refuses {
					upstream.takes.Store(true)
				}
				srv := newSchemaBridge(t)
				for id, at := range map[string]struct{ url, model string }{"first": {down.URL, tc.first}, "second": {upstream.server.URL, tc.second}} {
					p, err := openaiprov.New(id, config.ProviderConfig{BaseURL: at.url, APIKey: "test-key"})
					if err != nil {
						t.Fatal(err)
					}
					srv.registry.RegisterProvider(id, p, []string{at.model})
				}
				srv.handlers.tenantStore.Set("org-cache", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{tc.first: {tc.second}}}})
				w := askBridge(srv, "/v1/messages", `{"model":"`+tc.first+`","max_tokens":20,"stream":`+strconv.FormatBool(stream)+`,"messages":[{"role":"user","content":"where?"}],"output_config":{"format":{"type":"json_schema","schema":`+schema+`}}}`)
				bodies := upstream.sent()
				if w.Code != http.StatusOK || len(bodies) != tc.calls {
					t.Fatalf("status %d after %d calls of the second model: %s", w.Code, len(bodies), w.Body)
				}
				if sent := strings.Contains(bodies[len(bodies)-1], "json_schema"); sent != tc.sent {
					t.Errorf("the schema went to the second model = %t, want %t", sent, tc.sent)
				}
				if got := w.Header().Get("x-agentcc-translation-drops"); got != tc.drops {
					t.Errorf("named %q, want %q", got, tc.drops)
				}
			})
		}
	}
}

// Another refusal than one of the request itself is the client's to see, after one call.
func TestOnlyARefusedRequestIsSentOnceMore(t *testing.T) {
	const body = `{"model":"gpt-4o","max_tokens":20,"messages":[{"role":"user","content":"where?"}],"output_config":{"format":{"type":"json_schema","schema":{"type":"object","properties":{"city":{"type":"string"}},"required":["city"]}}}}`
	for status, calls := range map[int]int{400: 2, 404: 2, 413: 2, 422: 2, 401: 1, 402: 1, 403: 1} {
		upstream := newRefusingSchemas(t, chatAnswer, "")
		upstream.status.Store(int32(status))
		p, err := openaiprov.New("openai", config.ProviderConfig{BaseURL: upstream.server.URL, APIKey: "test-key"})
		if err != nil {
			t.Fatal(err)
		}
		srv := newSchemaBridge(t)
		srv.registry.RegisterProvider(p.ID(), p, []string{"gpt-4o"})
		w := askBridge(srv, "/v1/messages", body)
		if sent := upstream.sent(); len(sent) != calls || (w.Code == http.StatusOK) != (calls == 2) {
			t.Errorf("%d: status %d after %d calls", status, w.Code, len(sent))
		}
	}
}
