package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/orgfactory"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const oneTextKey = "sk-agentcc-one-text"

// oneTextGateway is a gateway with a cache, two providers and an org's checks.
// received keeps the bodies the providers get.
type oneTextGateway struct {
	srv      *Server
	mu       sync.Mutex
	received []string
}

func newOneTextGateway(t *testing.T, checks map[string]*tenant.GuardrailCheck) *oneTextGateway {
	t.Helper()
	return newOneTextGatewayWith(t, &tenant.GuardrailConfig{PipelineMode: "sequential", TimeoutMs: 5000, Checks: checks}, orgfactory.New(nil))
}

func newOneTextGatewayWith(t *testing.T, checks *tenant.GuardrailConfig, factory guardrails.DynamicFactory) *oneTextGateway {
	t.Helper()
	g := &oneTextGateway{}
	tries := map[string]int{}
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		body, _ := io.ReadAll(r.Body)
		var sent struct{ Model string }
		_ = json.Unmarshal(body, &sent)
		g.mu.Lock()
		g.received = append(g.received, string(body))
		tries[sent.Model]++
		try := tries[sent.Model]
		g.mu.Unlock()
		switch {
		case sent.Model == "always-busy" || sent.Model == "busy-once" && try == 1:
			http.Error(w, `{"error":{"message":"busy"}}`, http.StatusServiceUnavailable)
		case strings.HasPrefix(r.URL.Path, "/v1/threads") || strings.HasPrefix(r.URL.Path, "/v1/vector_stores"):
			fmt.Fprint(w, `{"id":"t","object":"thread"}`)
		default:
			r.Body = io.NopCloser(strings.NewReader(string(body)))
			(&dialectUpstream{reply: "hello"}).ServeHTTP(w, r)
		}
	}))
	t.Cleanup(upstream.Close)

	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "k", Key: oneTextKey, Owner: "o", KeyType: "internal", Metadata: map[string]string{"org_id": "org-one-text"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5", "busy-once", "always-busy"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("org-one-text", &tenant.OrgConfig{
		Cache:      &tenant.CacheConfig{Enabled: true},
		Guardrails: checks,
		Routing: &tenant.RoutingConfig{
			FallbackEnabled: true,
			ModelFallbacks:  map[string][]string{"always-busy": {"gpt-5.5"}},
			Retry:           &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{http.StatusServiceUnavailable}},
		},
	})
	engine := guardrails.NewEngine(config.GuardrailsConfig{Enabled: true, DefaultTimeout: 5 * time.Second}, nil)
	keys := auth.NewKeyStore(cfg.Auth)
	g.srv = New(cfg, "", registry, pipeline.NewEngine(
		authplugin.New(keys, true),
		guardrails.NewPlugin(engine, nil, factory, nil, store),
		cacheplugin.NewFromStore(cache.NewStore(100), time.Minute),
	), keys, engine, nil, nil, testModelDBPtr(), store, nil)
	g.srv.ready.Store(true)
	releaseTestServer(t, g.srv)
	return g
}

// send returns the answer to body and what the providers got for it.
func (g *oneTextGateway) send(path, body string) (*httptest.ResponseRecorder, []string) {
	g.mu.Lock()
	g.received = nil
	g.mu.Unlock()
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("Authorization", "Bearer "+oneTextKey)
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	g.mu.Lock()
	defer g.mu.Unlock()
	return w, slices.Clone(g.received)
}

// oneTextParts are ways to write one part, T its type, and what is sent.
var oneTextParts = []struct{ part, want string }{
	{`{"type":"T","text":"one"}`, `{"type":"T","text":"one"}`},
	{`{"type":"T","text":"one","Text":"two"}`, `{"type":"T","text":"one"}`},
	{`{"type":"T","TEXT":"two","text":"one"}`, `{"type":"T","text":"one"}`},
	{`{"type":"T","text":"two","text":"one"}`, `{"type":"T","text":"one"}`},
	{`{"type":"T","text":"two","te\u0078t":"one"}`, `{"type":"T","te\u0078t":"one"}`},
	{`{"type":"T","Text":"one"}`, `{"type":"T","text":"one"}`},
	{`{"type":"T","text":"one","Type":"image"}`, `{"type":"T","text":"one"}`},
	{`{"type":"image","type":"T","text":"one"}`, `{"type":"T","text":"one"}`},
	{`{"Type":"T","Text":"one"}`, `{"type":"T","text":"one"}`},
}

func TestMessagePartHasOneTypeAndOneText(t *testing.T) {
	g := newOneTextGateway(t, nil)
	for i, tc := range oneTextParts {
		for _, way := range []struct {
			name, path, body, kind string
			calls                  int
		}{
			{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":[PART]}]}`, "text", 1},
			{"chat, from the cache", "/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":[PART]}]}`, "text", 0},
			{"chat stream", "/v1/chat/completions", `{"model":"gpt-5.5","stream":true,"messages":[{"role":"user","name":"s","content":[PART]}]}`, "text", 1},
			{"chat retry", "/v1/chat/completions", `{"model":"busy-once","messages":[{"role":"user","content":[PART]}]}`, "text", 2},
			{"chat fallback", "/v1/chat/completions", `{"model":"always-busy","messages":[{"role":"user","name":"f","content":[PART]}]}`, "text", 3},
			{"responses", "/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":[PART]}]}`, "input_text", 1},
			{"responses stream", "/v1/responses", `{"model":"gpt-5.5","stream":true,"input":[{"role":"user","content":[PART]}]}`, "input_text", 1},
			{"thread", "/v1/threads", `{"messages":[{"role":"user","content":[PART]}]}`, "text", 1},
			{"thread message", "/v1/threads/t/messages", `{"role":"user","content":[PART]}`, "text", 1},
			{"thread run", "/v1/threads/runs", `{"assistant_id":"a","thread":{"messages":[{"role":"user","content":[PART]}]}}`, "text", 1},
		} {
			// The number makes each body new, except to the cache.
			number := fmt.Sprintf(`one %d`, i)
			fill := func(s string) string {
				return strings.NewReplacer(`"T"`, `"`+way.kind+`"`, `"one"`, `"`+number+`"`).Replace(s)
			}
			if way.name == "chat retry" && i > 0 {
				continue // the provider is busy for the first call only
			}
			part := tc.part
			if way.name == "chat retry" {
				part = oneTextParts[1].part
			}
			w, sent := g.send(way.path, strings.Replace(way.body, "PART", fill(part), 1))
			if w.Code != http.StatusOK {
				t.Errorf("%s, %s: status %d: %s", tc.part, way.name, w.Code, w.Body)
				continue
			}
			if way.calls == 0 && i > 0 {
				continue // the parts of one text and type are one entry
			}
			if len(sent) != way.calls {
				t.Errorf("%s, %s: %d calls, want %d", tc.part, way.name, len(sent), way.calls)
			}
			for _, body := range sent {
				if want := fill(tc.want); !strings.Contains(body, "["+want+"]") {
					t.Errorf("%s, %s: sent %s, want the part %s", tc.part, way.name, body, want)
				}
			}
		}
	}
}

// Every other field that holds text is sent once, too.
func TestTextFieldsAreSentOnce(t *testing.T) {
	g := newOneTextGateway(t, nil)
	for _, tc := range []struct{ path, body, want string }{
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"a"}],"Messages":[{"role":"user","content":"b"}]}`,
			`{"model":"gpt-5.5","messages":[{"role":"user","content":"a"}]}`},
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":"c"}],"me\u017f\u017fages":[]}`,
			`{"model":"gpt-5.5","messages":[{"role":"user","content":"c"}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"a","Input":"b","Instructions":"c"}`, `{"model":"gpt-5.5","input":"a","instructions":"c"}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","Content":"b","content":"a"}]}`, `{"model":"gpt-5.5","input":[{"role":"user","content":"a"}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"a","prompt":{"id":"p","variables":{"v":{"type":"input_text","Text":"b","text":"a"}}}}`,
			`{"model":"gpt-5.5","input":"a","prompt":{"id":"p","variables":{"v":{"type":"input_text","text":"a"}}}}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"a","tools":[{"type":"function","Name":"g","name":"f","parameters":{"Name":1,"name":2}}]}`,
			`{"model":"gpt-5.5","input":"a","tools":[{"type":"function","name":"f","parameters":{"Name":1,"name":2}}]}`},
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","Content":[{"type":"text","text":"a","Text":"b"}]}]}`,
			`{"model":"gpt-5.5","messages":[{"role":"user","content":[{"type":"text","text":"a"}]}]}`},
		{"/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":{"type":"refusal","Refusal":"b","refusal":"a","TITLE":"c"}}]}`,
			`{"model":"gpt-5.5","messages":[{"role":"user","content":{"type":"refusal","refusal":"a","title":"c"}}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":[{"type":"new_item","payload":{"text":"b","text":"a"}}]}`,
			`{"model":"gpt-5.5","input":[{"type":"new_item","payload":{"text":"a"}}]}`},
		{"/v1/responses", `{"model":"gpt-5.5","input":"a","prompt":{"id":"p","variables":{"v":"b","v":"a"}}}`,
			`{"model":"gpt-5.5","input":"a","prompt":{"id":"p","variables":{"v":"a"}}}`},
		{"/v1/threads/t/runs/r/submit_tool_outputs", `{"tool_outputs":[{"tool_call_id":"c","output":"a","Output":"b"}]}`, `{"tool_outputs":[{"tool_call_id":"c","output":"a"}]}`},
		{"/v1/vector_stores/v/search", `{"query":"a","Query":"b"}`, `{"query":"a"}`},
	} {
		w, sent := g.send(tc.path, tc.body)
		if w.Code != http.StatusOK || len(sent) != 1 || sent[0] != tc.want {
			t.Errorf("%s: status %d, sent %s, want %s", tc.body, w.Code, sent, tc.want)
		}
	}
}

// Every check reads a message part in one way, whatever is around it.
func TestChecksReadMessagePartsOneWay(t *testing.T) {
	const word = "zebra"
	check := func(action, remediation string) map[string]*tenant.GuardrailCheck {
		return map[string]*tenant.GuardrailCheck{"keyword-blocklist": {Enabled: true, Action: action, ConfidenceThreshold: .1,
			Config: map[string]interface{}{"words": []interface{}{word}, "remediation": remediation}}}
	}
	for name, checks := range map[string]map[string]*tenant.GuardrailCheck{
		"keyword-blocklist": check("block", ""),
		"input-validation":  {"input-validation": {Enabled: true, Action: "block", ConfidenceThreshold: .1, Config: map[string]interface{}{"deny_patterns": []interface{}{word}}}},
		"topic-restriction": {"topic-restriction": {Enabled: true, Action: "block", ConfidenceThreshold: .1, Config: map[string]interface{}{
			"forbidden_topics": []interface{}{map[string]interface{}{"name": "animals", "keywords": []interface{}{word}}}}}},
		"redact": check("log", "redact"),
	} {
		t.Run(name, func(t *testing.T) {
			g := newOneTextGateway(t, checks)
			parts := []string{
				`null,{"type":"text","text":"a zebra"}`, `{"type":"text","text":5},{"type":"text","text":"a zebra"}`,
				`{"type":"text","text":"a zebra"},{"type":"text","text":{"value":"x"}}`, `{"type":[1],"text":"x"},{"type":"text","text":"a zebra"}`,
				`{"type":"image_url","image_url":{"url":"https://example.com/a.png"},"text":5},{"type":"text","text":"a zebra"}`, `{"text":"a zebra"}`,
			}
			for _, p := range oneTextParts {
				parts = append(parts, strings.NewReplacer(`"T"`, `"text"`, `"one"`, `"a zebra"`).Replace(p.part))
			}
			for i, part := range parts {
				// The number makes each body new to the cache.
				part = strings.ReplaceAll(part, "a zebra", fmt.Sprintf("a zebra %d", i))
				w, sent := g.send("/v1/chat/completions", `{"model":"gpt-5.5","messages":[{"role":"user","content":[`+part+`]}]}`)
				if name == "redact" {
					if w.Code != http.StatusOK || len(sent) != 1 || strings.Contains(sent[0], word) || !strings.Contains(sent[0], "REDACTED") {
						t.Errorf("%s: status %d, sent %s", part, w.Code, sent)
					}
				} else if w.Code != http.StatusForbidden || len(sent) != 0 {
					t.Errorf("%s: status %d, sent %s", part, w.Code, sent)
				}
			}
		})
	}
}

// Every check reads the text of every part of a chat message, and a rewrite
// keeps the form of the part, on each way that a request takes.
func TestChecksReadTheTextOfEveryPart(t *testing.T) {
	const word = "zebra"
	contents := []string{
		`"a zebra"`,
		`[{"type":"text","text":"a zebra"}]`,
		`[{"type":"input_text","text":"a zebra"}]`,
		`[{"type":"output_text","text":"a zebra"}]`,
		`[{"type":"refusal","refusal":"a zebra"}]`,
		`[{"type":"new_part","text":"a zebra"}]`,
		`[{"type":"new_part","id":"i","title":"b","content":[{"type":"text","text":"a zebra"}]}]`,
		`["a zebra",{"type":"text","text":"b"}]`,
		`{"type":"text","text":"a zebra"}`,
		`{"type":"refusal","refusal":"a zebra"}`,
		`[{"type":"text","text":["b","a zebra"]}]`,
		`[{"type":"text","text":{"value":"a zebra","annotations":[{"type":"url_citation","url":"https://example.com/z"}]}}]`,
		`[{"type":"image_url","image_url":{"url":"https://example.com/a.png"},"text":"a zebra"}]`,
		`[{"type":"file","file":{"file_data":"QUFB","filename":"a.txt"},"text":"a zebra"},{"type":"text","text":"b"}]`,
	}
	ways := []struct {
		name, body string
		calls      int
	}{
		{"chat", `{"model":"gpt-5.5","messages":[{"role":"user","content":PART}]}`, 1},
		{"chat, again", `{"model":"gpt-5.5","messages":[{"role":"user","content":PART}]}`, 0},
		{"chat stream", `{"model":"gpt-5.5","stream":true,"messages":[{"role":"user","name":"s","content":PART}]}`, 1},
		{"chat retry", `{"model":"busy-once","messages":[{"role":"user","content":PART}]}`, 2},
		{"chat fallback", `{"model":"always-busy","messages":[{"role":"user","name":"f","content":PART}]}`, 3},
	}
	words := map[string]interface{}{"words": []interface{}{word}}
	redact := map[string]interface{}{"words": []interface{}{word}, "remediation": "redact"}
	for name, check := range map[string]*tenant.GuardrailCheck{
		"block":  {Enabled: true, Action: "block", ConfidenceThreshold: .1, Config: words},
		"redact": {Enabled: true, Action: "log", ConfidenceThreshold: .1, Config: redact},
	} {
		t.Run(name, func(t *testing.T) {
			for _, content := range contents {
				g := newOneTextGateway(t, map[string]*tenant.GuardrailCheck{"keyword-blocklist": check})
				for _, way := range ways {
					w, sent := g.send("/v1/chat/completions", strings.Replace(way.body, "PART", content, 1))
					if name == "block" {
						if w.Code != http.StatusForbidden || len(sent) != 0 {
							t.Errorf("%s, %s: status %d, sent %s", content, way.name, w.Code, sent)
						}
						continue
					}
					if w.Code != http.StatusOK || len(sent) != way.calls {
						t.Errorf("%s, %s: status %d, %d calls, want %d", content, way.name, w.Code, len(sent), way.calls)
					}
					want := `"content":` + strings.ReplaceAll(content, word, "[REDACTED:blocklist]")
					for _, body := range sent {
						if !strings.Contains(body, want) {
							t.Errorf("%s, %s: sent %s, want %s", content, way.name, body, want)
						}
					}
				}
			}
		})
	}
}

func TestItemText(t *testing.T) {
	for in, want := range map[string]string{
		`"a"`: "a", `null`: "", `7`: "",
		`[{"type":"input_text","text":"a"},{"type":"input_image","image_url":"u","text":"b"},{"type":"refusal","refusal":"c"},"d"]`: "a\nb\nc\nd",
		`[{"type":"reasoning_text","text":"a"},{"type":"document","text":"b"}]`:                                                     "a\nb",
	} {
		if got := itemText(json.RawMessage(in)); got != want {
			t.Errorf("%s: got %q, want %q", in, got, want)
		}
	}
}

func TestResponsesFileTextIsReadOnce(t *testing.T) {
	req := &models.ResponsesRequest{Input: json.RawMessage(`[{"role":"user","content":[{"type":"input_file","file_id":"f","text":"a zebra"},{"type":"input_text","text":"b"}]}]`)}
	view, _ := json.Marshal(selectedResponsesGuardrailRequest(req).Messages)
	if got := strings.Count(string(view), "zebra"); got != 1 {
		t.Errorf("read %d times in %s, want once", got, view)
	}
}

// An answer is read as it came, so a field that it repeats is checked and
// rewritten each time.
func TestAnswerWithARepeatedFieldIsCheckedWhole(t *testing.T) {
	const mail = "bob@example.com"
	for _, part := range []string{
		`{"type":"text","text":"a bob@example.com","text":"b"}`, `{"type":"text","text":"b","text":"a bob@example.com"}`,
		`{"type":"text","TEXT":"a bob@example.com","te\u0078t":"bob@example.com b"}`, `{"type":"refusal","refusal":"a bob@example.com","Refusal":"b"}`,
	} {
		for remediation, want := range map[string]string{"block": part, "mask": strings.ReplaceAll(part, mail, "***")} {
			g := pii.New(map[string]interface{}{"entities": []interface{}{"email"}, "remediation": remediation})
			answer := &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage("[" + part + "]")}}}}
			if got := g.Check(context.Background(), &guardrails.CheckInput{Response: answer}); got.Pass {
				t.Errorf("%s, %s: passed", part, remediation)
			}
			if got := string(answer.Choices[0].Message.Content); got != "["+want+"]" {
				t.Errorf("%s, %s: got %s", part, remediation, got)
			}
		}
	}
}

// mailCountCheck is pii-detection that also keeps how often each request it
// reads holds the mail address.
type mailCountCheck struct {
	*pii.PIIGuardrail
	mu    *sync.Mutex
	times *[]int
}

func (c mailCountCheck) Check(ctx context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	read, _ := json.Marshal(in.Request)
	c.mu.Lock()
	*c.times = append(*c.times, strings.Count(string(read), "bob@example.com"))
	c.mu.Unlock()
	return c.PIIGuardrail.Check(ctx, in)
}

func TestOrgAndKeyChecksReadTheTextOfAFileOnce(t *testing.T) {
	const body = `{"model":"gpt-5.5","input":[{"role":"user","content":[{"type":"input_file","file_id":"f","filename":"n","text":"to bob@example.com"},{"type":"input_text","text":"b"}]}]}`
	for _, remediation := range []string{"block", "redact"} {
		action := map[string]string{"block": "block", "redact": "log"}[remediation]
		checks := map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: action, ConfidenceThreshold: .1,
			Config: map[string]interface{}{"entities": []interface{}{"email"}, "remediation": remediation}}}
		for name, cfg := range map[string]*tenant.GuardrailConfig{
			"organization": {PipelineMode: "sequential", TimeoutMs: 5000, Checks: checks},
			"key policy":   {KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "p", Mode: "enforce", Priority: 1, KeyIDs: []string{"cfg_1"}, Checks: checks}}},
		} {
			if name == "key policy" && remediation == "block" {
				continue // refused before the checks: the file itself is not read
			}
			t.Run(name+", "+remediation, func(t *testing.T) {
				var mu sync.Mutex
				var times []int
				g := newOneTextGatewayWith(t, cfg, func(_ string, c map[string]interface{}) guardrails.Guardrail {
					return mailCountCheck{pii.New(c), &mu, &times}
				})
				w, sent := g.send("/v1/responses", body)
				mu.Lock()
				defer mu.Unlock()
				if len(times) == 0 || slices.ContainsFunc(times, func(n int) bool { return n != 1 }) {
					t.Errorf("the checks read the text %v times, want once each", times)
				}
				if remediation == "block" {
					if w.Code != http.StatusForbidden || len(sent) != 0 {
						t.Errorf("status %d, sent %s", w.Code, sent)
					}
					return
				}
				if want := strings.Replace(body, "bob@example.com", "[REDACTED:email]", 1); w.Code != http.StatusOK || len(sent) != 1 || sent[0] != want {
					t.Errorf("status %d %s, sent %s, want %s", w.Code, w.Body, sent, want)
				}
			})
		}
	}
}

// A mask on a route that sends the body as the client wrote it is written into
// the text of a media part too. When a match runs into that text, the text goes
// and the part stays.
func TestMaskOfTheTextOfAMediaPart(t *testing.T) {
	image := func(text string) string {
		return `{"type":"input_image","image_url":"https://example.com/a.png","text":"` + text + `"}`
	}
	part := func(text string) string { return `{"type":"input_text","text":"` + text + `"}` }
	for _, content := range []string{
		part("card 4111 1111 1111 1111") + "," + image("a caption") + "," + part("mail a@example.com"),
		part("card 4111 1111 1111 1111") + "," + image("mail a@example.com"),
		part("card 4111 1111") + "," + image("1111 1111 b"),
	} {
		g := newOneTextGateway(t, map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: "log", ConfidenceThreshold: .1,
			Config: map[string]interface{}{"entities": []interface{}{"email", "credit_card"}, "remediation": "mask"}}})
		for path, body := range map[string]string{
			"/v1/responses": `{"model":"gpt-5.5","input":[{"role":"user","content":[PARTS]}]}`,
			"/v1/threads":   `{"messages":[{"role":"user","content":[PARTS]}]}`,
		} {
			w, sent := g.send(path, strings.Replace(body, "PARTS", content, 1))
			if w.Code != http.StatusOK || len(sent) != 1 {
				t.Errorf("%s %s: status %d %s", path, content, w.Code, w.Body)
				continue
			}
			if strings.Contains(sent[0], "1111") || strings.Contains(sent[0], "a@example.com") || !strings.Contains(sent[0], `"image_url":"https://example.com/a.png"`) {
				t.Errorf("%s: sent %s", path, sent[0])
			}
		}
	}
}
