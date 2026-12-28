package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"runtime"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// contentProbe keeps the content of the first message as the credits step gets it.
// With replace it puts a copy in its place first, as a guardrail does.
type contentProbe struct {
	replace bool
	content json.RawMessage
}

func (p *contentProbe) Name() string  { return "content-probe" }
func (p *contentProbe) Priority() int { return 505 } // the run budget is 509, the credits 510

func (p *contentProbe) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if p.replace {
		rc.Request.Messages[0].Content = bytes.Clone(rc.Request.Messages[0].Content)
	}
	p.content = rc.Request.Messages[0].Content
	return pipeline.ResultContinue()
}

func (p *contentProbe) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// largeReads is how many allocations of more than 1 MB the reads of message
// content made so far. The runtime's memory profile has every one that is far
// above its sampling rate of 512 KB.
func largeReads() (n int64) {
	runtime.GC() // the profile is complete up to the collection before the last one
	runtime.GC()
	records := make([]runtime.MemProfileRecord, 1_000)
	for {
		size, ok := runtime.MemProfile(records, true)
		if ok {
			records = records[:size]
			break
		}
		records = make([]runtime.MemProfileRecord, size+1_000)
	}
	for _, r := range records {
		if r.AllocObjects == 0 || r.AllocBytes/r.AllocObjects < 1<<20 {
			continue
		}
		frames := runtime.CallersFrames(r.Stack())
		for more := true; more; {
			var f runtime.Frame
			if f, more = frames.Next(); strings.HasSuffix(f.Function, "models.parseMessageContent") {
				n += r.AllocObjects
				break
			}
		}
	}
	return n
}

// A large file in a message is read once for each request, also when a second
// attempt runs, and once more when a step before the credits replaced the content.
func TestLargeFileIsReadOnceForEachRequest(t *testing.T) {
	const second = "openai/gpt-6-sol"
	retry := managedOptIn()
	retry.Routing = &tenant.RoutingConfig{Retry: &tenant.RetryConfig{Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "2ms", OnStatusCodes: []int{http.StatusServiceUnavailable}}}
	fallback := ownKeyConfig(map[string][]string{limitModel: {second}})
	data := "JVBERi" + strings.Repeat("A", 8<<20-6)
	for path, part := range map[string]string{
		"/v1/chat/completions": `{"type":"file","file":{"file_data":"data:application/pdf;base64,` + data + `"}}`,
		"/v1/messages":         `{"type":"document","source":{"type":"base64","media_type":"application/pdf","data":"` + data + `"}}`,
	} {
		for _, tc := range []struct {
			name     string
			org      *tenant.OrgConfig
			attempts int
			replace  bool
		}{
			{"one attempt", managedOptIn(), 1, false},
			{"a retry", retry, 2, false},
			{"a fallback", fallback, 2, false},
			{"a fallback, content replaced", fallback, 2, true},
		} {
			t.Run(path+", "+tc.name, func(t *testing.T) {
				probe := &contentProbe{replace: tc.replace}
				g := newLimitGateway(t, tc.org, probe)
				g.grant(t, "org-m", plentyMicros)
				calls := 0
				answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					calls++
					w.Header().Set("Content-Type", "application/json")
					if calls < tc.attempts {
						w.WriteHeader(http.StatusServiceUnavailable)
						fmt.Fprint(w, `{"error":{"message":"down"}}`)
						return
					}
					fmt.Fprint(w, `{"id":"c1","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11}}`)
				})
				g.managed.responseWith.Store(&answer)
				before := largeReads()
				w := g.post(t, path, `{"model":"`+limitModel+`","max_tokens":64,"messages":[{"role":"user","content":[`+part+`]}]}`)
				made := largeReads() - before
				if w.Code != http.StatusOK || calls != tc.attempts {
					t.Fatalf("HTTP %d after %d calls: %.300s", w.Code, calls, w.Body)
				}
				before = largeReads()
				(models.Message{Role: "user", Content: bytes.Clone(probe.content)}).ParsedContent()
				one := largeReads() - before
				want := one
				if tc.replace {
					want = 2 * one
				}
				if one == 0 || made != want {
					t.Errorf("%d large allocations, want %d: one read makes %d", made, want, one)
				}
			})
		}
	}
}
