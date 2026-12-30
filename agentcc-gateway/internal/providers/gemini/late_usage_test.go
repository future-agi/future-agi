package gemini

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	finishWithoutCounts = `{"candidates":[{"content":{"role":"model","parts":[{"text":"It is 21 C."}]},"finishReason":"STOP"}],"modelVersion":"gemini-3.8-flash"}`
	lateCounts          = `{"usageMetadata":{"promptTokenCount":1200,"cachedContentTokenCount":800,"candidatesTokenCount":30,"thoughtsTokenCount":12,"totalTokenCount":1242},"modelVersion":"gemini-3.8-flash"}`
)

// lateStream is what a stream of these events gives. With open the provider keeps it open
// after them.
func lateStream(t *testing.T, open bool, events ...string) (usage *models.Usage, finishes int, err error, took time.Duration) {
	t.Helper()
	return lateStreamIn(t, context.Background(), open, events...)
}

func lateStreamIn(t *testing.T, ctx context.Context, open bool, events ...string) (usage *models.Usage, finishes int, err error, took time.Duration) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		for _, event := range events {
			fmt.Fprintf(w, "data: %s\n\n", event)
			w.(http.Flusher).Flush()
		}
		if open {
			<-r.Context().Done()
		}
	}))
	defer server.Close()
	started := time.Now()
	chunks, errs := newTestProvider(t, server.URL).StreamChatCompletion(ctx, basicRequest())
	for chunk := range chunks {
		usage = models.MergeUsage(usage, chunk.Usage)
		for _, choice := range chunk.Choices {
			if choice.FinishReason != nil {
				finishes++
			}
		}
	}
	return usage, finishes, <-errs, time.Since(started)
}

// The counts that follow the finish of a stream are those of its answer, with the output that
// Google leaves out of a count of zero.
func TestTheUsageAfterTheFinishIsRead(t *testing.T) {
	const partial = `{"usageMetadata":{"promptTokenCount":1200}}`
	for name, tc := range map[string]struct {
		events                  []string
		in, cached, out, reason int
	}{
		"after the finish":           {[]string{finishWithoutCounts, lateCounts}, 1200, 800, 42, 12},
		"after a part of the counts": {[]string{finishWithoutCounts, partial, lateCounts}, 1200, 800, 42, 12},
		"after what is no usage":     {[]string{finishWithoutCounts, `{}`, `not json`, lateCounts}, 1200, 800, 42, 12},
		"no output":                  {[]string{finishWithoutCounts, `{"usageMetadata":{"promptTokenCount":10,"totalTokenCount":10}}`}, 10, 0, 0, 0},
		"counts before it too":       {[]string{`{"candidates":[{"content":{"parts":[{"text":"It"}]}}],"usageMetadata":{"promptTokenCount":1200,"candidatesTokenCount":1,"totalTokenCount":1201}}`, finishWithoutCounts, lateCounts}, 1200, 800, 42, 12},
	} {
		for _, open := range []bool{false, true} {
			usage, finishes, err, took := lateStream(t, open, tc.events...)
			if err != nil || finishes != 1 || !usage.HasPromptTokens() || !usage.HasCompletionTokens() {
				t.Fatalf("%s, open %t: %d finishes, error %v, usage %+v", name, open, finishes, err, usage)
			}
			if usage.PromptTokens != tc.in || usage.PromptDetails.CachedTokens != tc.cached || usage.CompletionTokens != tc.out || usage.CompletionDetails.ReasoningTokens != tc.reason {
				t.Errorf("%s, open %t: %+v, want %d in, %d cached, %d out, %d reasoning", name, open, usage, tc.in, tc.cached, tc.out, tc.reason)
			}
			if took >= lateUsageWait {
				t.Errorf("%s, open %t: took %v", name, open, took)
			}
		}
	}
}

// What follows a finish changes nothing but the usage: a provider that is silent, one that
// fails and one that writes on leave a finished answer without an error.
func TestNothingButUsageIsReadAfterTheFinish(t *testing.T) {
	defer func(wait time.Duration) { lateUsageWait = wait }(lateUsageWait)
	lateUsageWait = 50 * time.Millisecond
	for name, events := range map[string][]string{
		"silent": {finishWithoutCounts},
		"fails":  {finishWithoutCounts, `{"error":{"code":503,"message":"overloaded","status":"UNAVAILABLE"}}`},
		"goes on": {finishWithoutCounts,
			`{"candidates":[{"content":{"parts":[{"text":"more"}]},"finishReason":"STOP"}]}`},
	} {
		for _, open := range []bool{false, true} {
			usage, finishes, err, took := lateStream(t, open, events...)
			if err != nil || finishes != 1 || usage.HasPromptTokens() || usage.HasCompletionTokens() || took > 5*time.Second {
				t.Errorf("%s, open %t: %d finishes, error %v, usage %+v after %v", name, open, finishes, err, usage, took)
			}
		}
	}
}

// The wait for the counts is over before the time of the call is, whichever limit that has,
// so that a finished answer does not end as one that ran out of time. Counts that come at
// once are still read.
func TestTheWaitForTheUsageEndsBeforeTheCallDoes(t *testing.T) {
	const limit = 800 * time.Millisecond
	for name, limited := range map[string]func(context.Context) (context.Context, context.CancelFunc){
		"the time of the whole call": func(ctx context.Context) (context.Context, context.CancelFunc) {
			return context.WithTimeout(ctx, limit)
		},
		"the time for each wait": func(ctx context.Context) (context.Context, context.CancelFunc) {
			return models.WithStreamLimit(ctx, limit)
		},
	} {
		for events, counted := range map[string]bool{finishWithoutCounts: false, finishWithoutCounts + "\n\ndata: " + lateCounts: true} {
			ctx, cancel := limited(context.Background())
			usage, finishes, err, took := lateStreamIn(t, ctx, true, events)
			if ctx.Err() != nil || err != nil || finishes != 1 || usage.HasCompletionTokens() != counted {
				t.Errorf("%s, counts %t: after %v the call has ended with %v; %d finishes, error %v, usage %+v", name, counted, took, ctx.Err(), finishes, err, usage)
			}
			cancel()
		}
	}
}
