package openai

import (
	"encoding/json"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// `prefix` on a message is sent to the upstreams that document it and to no
// other: a strict one answers 400 to a message field it does not know.
func TestMessagePrefixReachesOnlyUpstreamsThatDocumentIt(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  config.ProviderConfig
		want bool
	}{
		{"mistral", config.ProviderConfig{BaseURL: "https://api.mistral.ai"}, true},
		{"mistral behind a proxy", config.ProviderConfig{BaseURL: "https://proxy.example", Type: "mistral"}, true},
		{"deepseek beta", config.ProviderConfig{BaseURL: "https://api.deepseek.com/beta"}, true},
		{"deepseek", config.ProviderConfig{BaseURL: "https://api.deepseek.com"}, false},
		{"openai", config.ProviderConfig{BaseURL: "https://api.openai.com"}, false},
		{"groq", config.ProviderConfig{BaseURL: "https://api.groq.com/openai"}, false},
		{"other", config.ProviderConfig{BaseURL: "https://llm.example"}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p, err := New("p", tc.cfg)
			if err != nil {
				t.Fatal(err)
			}
			var req models.ChatCompletionRequest
			if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":"hi"},{"role":"assistant","content":"A","prefix":true}]}`), &req); err != nil {
				t.Fatal(err)
			}
			for _, stream := range []bool{false, true} {
				sent, err := json.Marshal(p.prepareChatRequest(&req, stream))
				if err != nil {
					t.Fatal(err)
				}
				if got := strings.Contains(string(sent), `"prefix":true`); got != tc.want {
					t.Errorf("stream=%v: prefix sent = %v, want %v: %s", stream, got, tc.want, sent)
				}
			}
		})
	}
}

// Two attempts of one request can overlap, and both read its messages. Run with
// -race.
func TestMessagePrefixInOverlappingAttempts(t *testing.T) {
	p, err := New("p", config.ProviderConfig{BaseURL: "https://api.mistral.ai"})
	if err != nil {
		t.Fatal(err)
	}
	for _, last := range []string{`{"role":"user","content":"hi"}`, `{"role":"assistant","content":"A","prefix":true}`} {
		var req models.ChatCompletionRequest
		if err := json.Unmarshal([]byte(`{"model":"m","messages":[{"role":"user","content":"hi"},`+last+`]}`), &req); err != nil {
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		for range 8 {
			wg.Go(func() {
				if sent, err := json.Marshal(p.prepareChatRequest(&req, false)); err != nil || strings.Contains(string(sent), `"prefix":true`) != strings.Contains(last, "prefix") {
					t.Errorf("sent %s, error %v", sent, err)
				}
			})
		}
		wg.Wait()
	}
}
