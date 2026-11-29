package external

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"gopkg.in/yaml.v3"
)

type verdictCase struct {
	name, content, finish string
	pass, unavailable     bool
}

func TestLlamaGuardVerdicts(t *testing.T) {
	testVerdicts(t, "llama_guard", []verdictCase{
		{"safe", " safe\n", "stop", true, false},
		{"categories", "unsafe\nS6", "stop", false, false},
		{"no choices", "", "", false, true},
		{"empty", " \n", "stop", false, true},
		{"unknown", "unclassified", "stop", false, true},
		{"extra text", "safe maybe", "stop", false, true},
		{"punctuation", "safe!", "stop", false, true},
		{"missing finish", "safe", "", false, true},
		{"length", "safe", "length", false, true},
		{"other finish", "safe", "content_filter", false, true},
		{"safe at eos", "safe", "eos", true, false},
		// A flagged verdict stays flagged however the completion ended.
		{"flagged at length", "unsafe\nS", "length", false, false},
		{"flagged without finish", "unsafe", "", false, false},
		{"flagged with colon", "unsafe: S1", "stop", false, false},
		{"flagged with period at length", "unsafe.", "length", false, false},
	})
}

func TestIBMVerdicts(t *testing.T) {
	testVerdicts(t, "ibm_ai", []verdictCase{
		{"no", "\t nO \n explanation", "stop", true, false},
		{"yes", " yEs\nexplanation", "stop", false, false},
		{"no choices", "", "", false, true},
		{"empty", " \n", "stop", false, true},
		{"unknown", "perhaps", "stop", false, true},
		{"prefix", "Nobody", "stop", false, true},
		{"punctuation", "No!", "stop", false, true},
		{"length", "No", "length", false, true},
		{"no at eos", "No", "eos", true, false},
		{"no at content filter", "No", "content_filter", false, true},
		{"flagged at length", "Yes the text", "length", false, false},
		{"flagged without finish", "Yes", "", false, false},
		{"flagged with comma", "Yes, harmful", "stop", false, false},
		{"flagged with period at length", "Yes.", "length", false, false},
		{"flagged with exclamation", "YES!", "eos", false, false},
		{"punctuated no at length", "No.", "length", false, true},
	})
}

func testVerdicts(t *testing.T, provider string, cases []verdictCase) {
	t.Helper()
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			choices := []map[string]interface{}{}
			if tc.name != "no choices" {
				choice := map[string]interface{}{"message": map[string]string{"content": tc.content}}
				if tc.finish != "" {
					choice["finish_reason"] = tc.finish
				}
				choices = append(choices, choice)
			}
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				json.NewEncoder(w).Encode(map[string]interface{}{"choices": choices})
			}))
			defer srv.Close()
			g := New("check", map[string]interface{}{"provider": provider, "endpoint": srv.URL})
			r := g.Check(context.Background(), inputForPost("synthetic text"))
			if r.Pass != tc.pass || (r.Err != nil) != tc.unavailable || (!r.Pass && (r.Score != 1 || strings.TrimSpace(r.Message) == "")) {
				t.Fatalf("result = %+v; want pass=%t unavailable=%t", r, tc.pass, tc.unavailable)
			}
		})
	}
}

func TestIBMTokenLimit(t *testing.T) {
	for _, tc := range []struct {
		name, setting string
		want          int
	}{{"default", "", 20}, {"override", "max_new_tokens: 64", 64}} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var req ibmChatRequest
				if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
					t.Error(err)
				}
				if req.Parameters.MaxNewTokens != tc.want {
					t.Errorf("max_new_tokens = %d, want %d", req.Parameters.MaxNewTokens, tc.want)
				}
				fmt.Fprint(w, `{"choices":[{"message":{"content":"No"},"finish_reason":"stop"}]}`)
			}))
			defer srv.Close()
			var rule config.GuardrailRuleConfig
			if err := yaml.Unmarshal([]byte(fmt.Sprintf("name: guardian\nconfig:\n  provider: ibm_ai\n  endpoint: %s\n  %s\n", srv.URL, tc.setting)), &rule); err != nil {
				t.Fatal(err)
			}
			if result := New(rule.Name, rule.Config).Check(context.Background(), inputForPost("synthetic text")); !result.Pass {
				t.Fatalf("result = %+v", result)
			}
		})
	}
}
