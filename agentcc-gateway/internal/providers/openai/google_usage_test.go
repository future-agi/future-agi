package openai

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestGoogleThinkingTokensCountAsOutput(t *testing.T) {
	cases := []struct {
		name, provider, usage string
		completion, thinking  int
	}{
		{"only in the total", "google", `{"prompt_tokens":40,"completion_tokens":4,"total_tokens":142}`, 102, 98},
		{"stated beside the output", "vertex", `{"prompt_tokens":14,"completion_tokens":21,"total_tokens":113,"completion_tokens_details":{"reasoning_tokens":78}}`, 99, 78},
		{"no visible output", "gemini", `{"prompt_tokens":25,"total_tokens":106,"completion_tokens_details":{"reasoning_tokens":81}}`, 81, 81},
		{"more in the total than the stated thinking", "vertex", `{"prompt_tokens":10,"completion_tokens":5,"total_tokens":40,"completion_tokens_details":{"reasoning_tokens":20}}`, 25, 20},
		{"no output count", "google", `{"prompt_tokens":10,"total_tokens":40}`, 30, 0},
		{"no output count beside the thinking", "google", `{"prompt_tokens":10,"total_tokens":40,"completion_tokens_details":{"reasoning_tokens":20}}`, 30, 20},
		{"counts that add up", "google", `{"prompt_tokens":10,"completion_tokens":30,"total_tokens":40,"completion_tokens_details":{"reasoning_tokens":20}}`, 30, 20},
		{"no total", "google", `{"prompt_tokens":10,"completion_tokens":30}`, 30, 0},
		{"another provider", "openai", `{"prompt_tokens":40,"completion_tokens":4,"total_tokens":142}`, 4, 0},
	}
	for _, tc := range cases {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, stream %v", tc.name, stream), func(t *testing.T) {
				srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: {\"id\":\"1\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":\"stop\"}],\"usage\":%s}\n\ndata: [DONE]\n\n", tc.usage)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, `{"id":"1","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":`+tc.usage+`}`)
				}))
				defer srv.Close()
				p, err := New("test", config.ProviderConfig{BaseURL: srv.URL, Type: tc.provider})
				if err != nil {
					t.Fatal(err)
				}
				defer p.Close()

				usage := usageOf(t, p, stream)

				if usage == nil {
					t.Fatal("no usage")
				}
				usage.ParseDetails()
				if usage.CompletionTokens != tc.completion || usage.CompletionDetails.ReasoningTokens != tc.thinking || !usage.HasCompletionTokens() {
					t.Fatalf("output %d with %d thinking (reported %v), want %d with %d",
						usage.CompletionTokens, usage.CompletionDetails.ReasoningTokens, usage.HasCompletionTokens(), tc.completion, tc.thinking)
				}
			})
		}
	}
}

// Before the end of a stream, a usage without an output count does not measure the output.
func TestGoogleInterimUsageLeavesTheOutputUnmeasured(t *testing.T) {
	const (
		text    = `{"index":0,"delta":{"content":"hi"}}`
		ended   = `{"index":0,"delta":{},"finish_reason":"stop"}`
		stated  = `{"prompt_tokens":25,"total_tokens":106,"completion_tokens_details":{"reasoning_tokens":81}}`
		inTotal = `{"prompt_tokens":25,"total_tokens":106}`
		full    = `{"prompt_tokens":25,"completion_tokens":40,"total_tokens":146,"completion_tokens_details":{"reasoning_tokens":81}}`
	)
	two := 2
	cases := []struct {
		name              string
		n                 *int
		chunks            [][2]string // the choices and the usage of each
		measured          bool
		completion, floor int
	}{
		{"stated thinking", nil, [][2]string{{text, stated}}, false, 81, 81},
		{"thinking in the total only", nil, [][2]string{{text, inTotal}}, false, 0, 0},
		{"the end states the output", nil, [][2]string{{text, stated}, {ended, full}}, true, 121, 81},
		{"the usage follows the end", nil, [][2]string{{text, "null"}, {ended, "null"}, {"", inTotal}}, true, 81, 0},
		{"one of two answers has ended", &two, [][2]string{{ended, stated}}, false, 81, 81},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				for _, chunk := range tc.chunks {
					fmt.Fprintf(w, "data: {\"id\":\"1\",\"model\":\"m\",\"choices\":[%s],\"usage\":%s}\n\n", chunk[0], chunk[1])
				}
				io.WriteString(w, "data: [DONE]\n\n")
			}))
			defer srv.Close()
			p, err := New("test", config.ProviderConfig{BaseURL: srv.URL, Type: "google"})
			if err != nil {
				t.Fatal(err)
			}
			defer p.Close()
			var usage *models.Usage
			chunks, _ := p.StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{
				Model: "m", N: tc.n, Messages: []models.Message{{Role: "user", Content: []byte(`"hello"`)}}})
			for chunk := range chunks {
				usage = models.MergeUsage(usage, chunk.Usage)
			}
			if usage == nil {
				t.Fatal("no usage")
			}
			if usage.HasCompletionTokens() != tc.measured || usage.CompletionTokens != tc.completion || usage.CompletionTokenFloor() != tc.floor {
				t.Fatalf("output %d (measured %v, floor %d), want %d (%v, %d)", usage.CompletionTokens,
					usage.HasCompletionTokens(), usage.CompletionTokenFloor(), tc.completion, tc.measured, tc.floor)
			}
		})
	}
}

func usageOf(t *testing.T, p *Provider, stream bool) *models.Usage {
	t.Helper()
	req := &models.ChatCompletionRequest{Model: "m", Messages: []models.Message{{Role: "user", Content: []byte(`"hello"`)}}}
	if !stream {
		answer, err := p.ChatCompletion(context.Background(), req)
		if err != nil {
			t.Fatal(err)
		}
		return answer.Usage
	}
	var usage *models.Usage
	chunks, errs := p.StreamChatCompletion(context.Background(), req)
	for chunk := range chunks {
		if chunk.Usage != nil {
			usage = chunk.Usage
		}
	}
	select {
	case err := <-errs:
		if err != nil {
			t.Fatal(err)
		}
	default:
	}
	return usage
}

func TestGoogleOpenAICompatibleHosts(t *testing.T) {
	for base, want := range map[string]bool{
		"https://generativelanguage.googleapis.com/v1beta/openai":                 true,
		"https://us-central1-aiplatform.googleapis.com/v1/projects/p/endpoints":   true,
		"https://aiplatform.googleapis.com/v1/projects/p/endpoints":               true,
		"https://aiplatform.eu.rep.googleapis.com/v1/projects/p/endpoints":        true,
		"https://api.openai.com/v1":                                               false,
		"https://generativelanguage.googleapis.com.example.invalid/v1beta/openai": false,
	} {
		p, err := New("test", config.ProviderConfig{BaseURL: base})
		if err != nil {
			t.Fatal(err)
		}
		if got := p.thinksOutsideOutput(); got != want {
			t.Errorf("%s: %v, want %v", base, got, want)
		}
		_ = p.Close()
	}
}
