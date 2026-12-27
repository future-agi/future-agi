package server

import (
	"fmt"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

// A stream that the provider marks as failed, or an Anthropic or Bedrock stream that
// ends after output without its terminal event, is an error for the caller; a Gemini
// or Cohere stream that the provider closes in good order without a finish reason is
// an answer. On credits all of them cost what they used.
func TestABrokenStreamCostsWhatItDid(t *testing.T) {
	const (
		cohereStart = "data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\n"
		gemini      = "data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"hello\"}]}}]%s}\n\n"
		cohere      = "data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\ndata: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"hello\"}}}}\n\n"
		withUsage   = "data: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"ERROR\",\"usage\":{\"tokens\":{\"input_tokens\":10,\"output_tokens\":500}}}}\n\n"
	)
	aws := func(event, payload string) string {
		w := httptest.NewRecorder()
		presenceAWSFrame(w, event, payload)
		return w.Body.String()
	}
	claude := func(line string) (stream string) {
		for _, event := range []string{`{"type":"message_start","message":{"id":"m","model":"m","usage":{"input_tokens":10,"output_tokens":1}}}`,
			`{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}`} {
			if line == "" {
				stream += aws("chunk", event)
			} else {
				stream += fmt.Sprintf(line, event)
			}
		}
		return stream
	}
	for name, tc := range map[string]struct {
		adapter      int
		stream       string
		small, large int64 // with an output limit of 64 and of 4096 tokens
		fails        bool
	}{
		"Gemini, nothing told":           {3, fmt.Sprintf(gemini, ""), 656, 40976, false},
		"Gemini, thoughts told":          {3, fmt.Sprintf(gemini, `,"usageMetadata":{"promptTokenCount":10,"thoughtsTokenCount":500,"totalTokenCount":510}`) + fmt.Sprintf(gemini, ""), 5303, 40976, false},
		"Cohere, nothing told":           {4, cohere, 656, 40976, false},
		"Cohere, ERROR and usage":        {4, cohere + withUsage, 5271, 5271, true},
		"Cohere, no text and usage":      {4, cohereStart + withUsage, 5271, 5271, true},
		"Anthropic, the input told":      {2, claude("data: %s\n\n"), 656, 40976, true},
		"Bedrock, the input told":        {5, claude(""), 656, 40976, true},
		"Bedrock converse, nothing told": {6, aws("messageStart", `{"role":"assistant"}`) + aws("contentBlockDelta", `{"contentBlockIndex":0,"delta":{"text":"hello"}}`), 656, 40976, true},
		"Cohere, no text, nothing told":  {4, cohereStart + "data: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"ERROR\"}}\n\n", 0, 0, true},
	} {
		for limit, want := range map[int]int64{64: tc.small, 4096: tc.large} {
			for _, path := range managedSurfaces {
				t.Run(fmt.Sprintf("%s/%d/%s", name, limit, path), func(t *testing.T) {
					up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != http.MethodPost {
							w.WriteHeader(http.StatusNotFound)
							return
						}
						_, _ = io.Copy(io.Discard, r.Body)
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = io.WriteString(w, tc.stream)
					}))
					defer up.Close()
					a := upInt2Adapters[tc.adapter]
					g := upInt2Gateway(t, a, up.URL)
					w := postAs(g.srv, managedOrgKey, path, fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":%d,"messages":[{"role":"user","content":"hi"}]}`, a.model, limit))
					spent, held := settledAccount(t, g)
					if spent != want || held != 0 || strings.Contains(w.Body.String(), `"error"`) != tc.fails {
						t.Errorf("charged %d, held %d, want %d and an error: %t: %s", spent, held, want, tc.fails, w.Body.String())
					}
				})
			}
		}
	}
}

// Each attempt at such a call costs what it used.
func TestABrokenStreamThatIsSentAgainCostsEachAttempt(t *testing.T) {
	const (
		start  = "data: {\"type\":\"message-start\",\"id\":\"c1\"}\n\n"
		failed = start + "data: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"ERROR\",\"usage\":{\"tokens\":{\"input_tokens\":10,\"output_tokens\":500}}}}\n\n"
		whole  = start + "data: {\"type\":\"content-delta\",\"delta\":{\"message\":{\"content\":{\"text\":\"hello\"}}}}\n\n" +
			"data: {\"type\":\"message-end\",\"delta\":{\"finish_reason\":\"COMPLETE\",\"usage\":{\"tokens\":{\"input_tokens\":10,\"output_tokens\":100}}}}\n\n"
		one, wholeOne = 5271, 1071
	)
	retry := managedOptIn()
	retry.Routing = &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "2ms", OnStatusCodes: []int{http.StatusBadGateway}}}
	a := upInt2Adapters[4]
	fallback := managedOptIn()
	fallback.Routing = &tenant.RoutingConfig{FallbackEnabled: true, ModelFallbacks: map[string][]string{a.model: {upInt2Spare}}}
	for name, tc := range map[string]struct {
		org     *tenant.OrgConfig
		answers []string
		want    int64
		text    bool
	}{
		"no second try":              {managedOptIn(), []string{failed}, one, false},
		"a retry, whole":             {retry, []string{failed, whole}, one + wholeOne, true},
		"a retry that breaks too":    {retry, []string{failed, failed}, 2 * one, false},
		"a fallback, whole":          {fallback, []string{failed, whole}, one + wholeOne, true},
		"a fallback that breaks too": {fallback, []string{failed, failed}, 2 * one, false},
	} {
		for _, path := range managedSurfaces {
			t.Run(name+path, func(t *testing.T) {
				var calls atomic.Int64
				up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						w.WriteHeader(http.StatusNotFound)
						return
					}
					_, _ = io.Copy(io.Discard, r.Body)
					w.Header().Set("Content-Type", "text/event-stream")
					_, _ = io.WriteString(w, tc.answers[min(int(calls.Add(1)), len(tc.answers))-1])
				}))
				defer up.Close()
				g := upInt2Gateway(t, a, up.URL)
				g.tenants.Set("org-m", tc.org)
				w := postAs(g.srv, managedOrgKey, path, fmt.Sprintf(`{"model":%q,"stream":true,"max_tokens":4096,"messages":[{"role":"user","content":"hi"}]}`, a.model))
				spent, held := settledAccount(t, g)
				if spent != tc.want || held != 0 || calls.Load() != int64(len(tc.answers)) || strings.Contains(w.Body.String(), "hello") != tc.text {
					t.Errorf("%d calls charged %d, held %d, want %d and %d: %s", calls.Load(), spent, held, len(tc.answers), tc.want, w.Body.String())
				}
			})
		}
	}
}
