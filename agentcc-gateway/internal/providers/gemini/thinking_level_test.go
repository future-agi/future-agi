package gemini

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// TestGeminiGetsALevelThatItsModelHas: Google answers 400 to a thinkingLevel that the
// model does not have, and to any level for Gemini 2.5.
func TestGeminiGetsALevelThatItsModelHas(t *testing.T) {
	level := func(name string) string { return `{"includeThoughts":true,"thinkingLevel":"` + name + `"}` }
	budget := func(n string) string { return `{"includeThoughts":true,"thinkingBudget":` + n + `}` }
	for _, tc := range []struct{ model, asked, want, onVertex string }{ // onVertex when it differs
		{"gemini-4-carbon", `"reasoning_effort":"minimal"`, level("low"), ""},
		{"gemini-4-carbon", `"reasoning_effort":"none"`, level("low"), ""},
		{"gemini-4-carbon", `"reasoning_effort":"medium"`, level("medium"), ""},
		{"gemini-4-carbon", `"reasoning_effort":"xhigh"`, level("high"), ""},
		{"gemini-4-neon", `"reasoning_effort":"xhigh"`, level("xhigh"), ""},
		{"gemini-4-neon", `"reasoning_effort":"max"`, level("xhigh"), ""},
		{"gemini-helium", `"reasoning_effort":"minimal"`, level("minimal"), ""},
		{"gemini-3.8-flash", `"reasoning_effort":"MINIMAL"`, level("low"), ""},
		{"gemini-3.1-pro-preview", `"reasoning_effort":"minimal"`, level("low"), ""},
		{"gemini-3-pro-preview", `"reasoning_effort":"medium"`, level("low"), ""},
		{"gemini-3.1-flash-lite", `"reasoning_effort":"none"`, level("minimal"), ""},
		// Not on the list, or not a level: as the caller wrote it.
		{"gemini-3.1-flash-lite-image", `"reasoning_effort":"low"`, level("low"), ""},
		{"gemini-9-flash", `"reasoning_effort":"minimal"`, level("minimal"), ""},
		{"gemini-4-carbon", `"reasoning_effort":"odd"`, level("odd"), ""},
		{"gemini-4-carbon", `"thinking_budget":2000`, budget("2000"), ""},
		{"gemini-4-carbon", `"seed":1`, "", ""},
		{"gemini-2.5-flash-lite", `"reasoning_effort":"low"`, budget("1024"), ""},
		{"gemini-2.5-flash-lite", `"reasoning_effort":"medium"`, budget("8192"), ""},
		{"gemini-2.5-flash-lite-preview-09-2025", `"reasoning_effort":"high"`, budget("24576"), ""},
		{"gemini-2.5-flash-lite", `"reasoning_effort":"none"`, `{"thinkingBudget":0}`, ""},
		// Gemini 2.5 accepts numeric thinkingBudget on every endpoint.
		{"gemini-2.5-flash", `"reasoning_effort":"low"`, budget("1024"), ""},
		{"gemini-2.5-pro", `"reasoning_effort":"high"`, budget("24576"), ""},
		{"gemini-2.5-pro", `"reasoning_effort":"none"`, budget("128"), ""},
		{"gemini-2.5-pro", `"reasoning_effort":"xhigh"`, budget("24576"), ""},
		{"gemini-2.5-flash", `"reasoning_effort":"none"`, `{"thinkingBudget":0}`, ""},
		{"gemini-2.5-flash", `"reasoning_effort":"max"`, budget("24576"), ""},
		{"gemini-3.7-flash", `"reasoning_effort":"minimal"`, level("low"), ""},
		{"gemini-3.7-flash", `"reasoning_effort":"max"`, level("high"), ""},
		{"gemini-3.5-flash", `"reasoning_effort":"none"`, level("minimal"), ""},
		{"gemini-3.5-flash", `"reasoning_effort":"xhigh"`, level("high"), ""},
		{"gemini-3.5-flash-lite", `"reasoning_effort":"xhigh"`, level("high"), ""},
		{"gemini-3.8-flash-cyber", `"reasoning_effort":"none"`, level("low"), ""},
		{"gemini-4-argon-cyber-permissive", `"reasoning_effort":"xhigh"`, level("high"), ""},
	} {
		for _, vertexAI := range []bool{false, true} {
			for _, stream := range []bool{false, true} {
				var sent struct {
					GenerationConfig struct{ ThinkingConfig json.RawMessage }
				}
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if err := json.NewDecoder(r.Body).Decode(&sent); err != nil && err != io.EOF {
						t.Error(err)
					}
					w.WriteHeader(http.StatusTeapot) // only the request counts
				}))
				p, err := New("gemini", config.ProviderConfig{BaseURL: server.URL, APIKey: "synthetic-key"})
				if err != nil {
					t.Fatal(err)
				}
				p.vertexAI = vertexAI
				var req models.ChatCompletionRequest
				if err := json.Unmarshal([]byte(`{"model":"`+tc.model+`","messages":[{"role":"user","content":"hi"}],`+tc.asked+`}`), &req); err != nil {
					t.Fatal(err)
				}
				if stream {
					chunks, errs := p.StreamChatCompletion(context.Background(), &req)
					for range chunks {
					}
					<-errs
				} else {
					_, _ = p.ChatCompletion(context.Background(), &req)
				}
				server.Close()
				want := tc.want
				if vertexAI && tc.onVertex != "" {
					want = tc.onVertex
				}
				if got := string(sent.GenerationConfig.ThinkingConfig); got != want {
					t.Errorf("%s with %s, Vertex AI %v, stream %v: thinkingConfig %s, want %s", tc.model, tc.asked, vertexAI, stream, got, want)
				}
			}
		}
	}
}

func TestFitLevelClearsBudgetForGemini3AndKeepsBoundedBudgetFor25(t *testing.T) {
	levelConfig := &geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: "high", ThinkingBudget: func() *int { n := 64000; return &n }()}
	fitLevel(levelConfig, "gemini-3.1-pro", false)
	if levelConfig.ThinkingBudget != nil || levelConfig.ThinkingLevel != "high" {
		t.Fatalf("Gemini 3 config = %+v, want level=high budget=nil", levelConfig)
	}
	for _, level := range []string{"low", "medium", "high"} {
		t.Run(level, func(t *testing.T) {
			c := &geminiThinkingConfig{IncludeThoughts: true, ThinkingLevel: level}
			fitLevel(c, "gemini-2.5-flash", false)
			if c.ThinkingLevel != "" || c.ThinkingBudget == nil || *c.ThinkingBudget <= 0 || *c.ThinkingBudget > 24576 {
				t.Fatalf("Gemini 2.5 config = %+v, want bounded budget", c)
			}
		})
	}
}
