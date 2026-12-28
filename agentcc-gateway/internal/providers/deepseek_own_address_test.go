package providers

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// deepSeekProxy stands for a server of an organization with DeepSeek behind it, and a
// model of a maker that refuses a field it does not know. It keeps what each call had:
// "deep -", "deep +" with the field in every earlier turn.
type deepSeekProxy struct {
	mu    sync.Mutex
	calls []string
	words string // of DeepSeek's refusal
}

func (d *deepSeekProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	raw, _ := io.ReadAll(r.Body)
	var req struct {
		Model    string `json:"model"`
		Stream   bool   `json:"stream"`
		Messages []map[string]json.RawMessage
	}
	if r.Method != http.MethodPost || json.Unmarshal(raw, &req) != nil {
		fmt.Fprint(w, `{"data":[]}`)
		return
	}
	with, without := 0, 0
	for _, m := range req.Messages {
		if string(m["role"]) == `"assistant"` {
			if m["reasoning_content"] != nil {
				with++
			} else {
				without++
			}
		}
	}
	mark := map[bool]string{true: " +", false: " -"}[with > 0]
	d.mu.Lock()
	d.calls = append(d.calls, req.Model+mark)
	d.mu.Unlock()
	refuse := ""
	switch {
	case req.Model == "deep" && without > 0:
		refuse = d.words
	case req.Model == "strict" && with > 0:
		refuse = "property 'reasoning_content' is unsupported"
	case req.Model == "both":
		refuse = d.words
	}
	if refuse != "" {
		w.WriteHeader(http.StatusBadRequest)
		fmt.Fprintf(w, `{"error":{"message":%q,"type":"invalid_request_error","code":"invalid_request_error"}}`, refuse)
		return
	}
	if req.Stream {
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}`+"\n\ndata: [DONE]\n\n")
		return
	}
	fmt.Fprint(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]}`)
}

func (d *deepSeekProxy) took() string {
	d.mu.Lock()
	defer d.mu.Unlock()
	calls := strings.Join(d.calls, ", ")
	d.calls = nil
	return calls
}

// An organization's own entry for DeepSeek behind its own address, as the gateway
// builds it: the server is asked as before, once more when it says that the field is
// missing, and with the field at once from then on. A model that refuses the field
// never gets it.
func TestDeepSeekOfAnOrganizationBehindItsOwnAddress(t *testing.T) {
	const history = `{"model":%q,"tools":[{"type":"function","function":{"name":"look"}}],"messages":[{"role":"user","content":"hi"},{"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"look","arguments":"{}"}}]},{"role":"tool","tool_call_id":"c1","content":"x"}]}`
	const first = `{"model":%q,"tools":[{"type":"function","function":{"name":"look"}}],"messages":[{"role":"user","content":"hi"}]}`
	for _, words := range []string{
		"The `reasoning_content` in the thinking mode must be passed back to the API.",
		"Missing `reasoning_content` field in the assistant message at message index 1.",
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%.7s/stream=%t", words, stream), func(t *testing.T) {
				proxy := &deepSeekProxy{words: words}
				server := httptest.NewServer(proxy)
				t.Cleanup(server.Close)
				// The address comes from the operator's entry: a loopback one is never
				// taken from an organization.
				cache := NewOrgProviderCache(map[string]config.ProviderConfig{"deepseek": {BaseURL: server.URL, APIFormat: "openai"}}, true)
				entry := &tenant.ProviderConfig{Enabled: true, APIKey: "k", Models: []string{"deep", "strict", "both"}}
				ask := func(body, model string) error {
					p, err := cache.GetOrCreateWithTenantConfig("org-1", "deepseek", "k", entry)
					if err != nil {
						t.Fatal(err)
					}
					var req models.ChatCompletionRequest
					if err := json.Unmarshal([]byte(fmt.Sprintf(body, model)), &req); err != nil {
						t.Fatal(err)
					}
					if !stream {
						_, err := p.ChatCompletion(t.Context(), &req)
						return err
					}
					req.Stream = true
					chunks, errs := p.StreamChatCompletion(t.Context(), &req)
					for range chunks {
					}
					return <-errs
				}
				proxy.took()
				for _, step := range []struct{ body, model, want, refused string }{
					{first, "deep", "deep -", ""},
					{history, "strict", "strict -", ""},
					{history, "deep", "deep -, deep +", ""},
					{history, "deep", "deep +", ""},
					{history, "strict", "strict -", ""},
					{history, "both", "both -, both +", "reasoning_content"},
					{history, "both", "both -, both +", "reasoning_content"}, // it did not help, so it is not remembered
				} {
					err := ask(step.body, step.model)
					if got := proxy.took(); got != step.want || (err != nil) != (step.refused != "") || err != nil && !strings.Contains(err.Error(), step.refused) {
						t.Errorf("%s was asked %q, want %q; error %v", step.model, got, step.want, err)
					}
				}
			})
		}
	}
}

// An operator's entry with the name deepseek at a server that refuses the field works
// as before.
func TestAnEntryNamedDeepSeekGetsNothingThatItsServerRefuses(t *testing.T) {
	proxy := &deepSeekProxy{}
	server := httptest.NewServer(proxy)
	t.Cleanup(server.Close)
	p, err := createProvider("deepseek", config.ProviderConfig{BaseURL: server.URL, APIKey: "k", APIFormat: "openai"})
	if err != nil {
		t.Fatal(err)
	}
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(`{"model":"strict","tools":[{"type":"function","function":{"name":"look"}}],"messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"hello"},{"role":"user","content":"and?"}]}`), &req); err != nil {
		t.Fatal(err)
	}
	if _, err := p.ChatCompletion(t.Context(), &req); err != nil || proxy.took() != "strict -" {
		t.Errorf("error %v", err)
	}
}
