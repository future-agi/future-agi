package server

import (
	"bytes"
	"context"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
)

// largeLog collects the lines about answers that are too large to store.
type largeLog struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (l *largeLog) Write(p []byte) (int, error) {
	l.mu.Lock()
	defer l.mu.Unlock()
	return l.buf.Write(p)
}

func (l *largeLog) lines() (lines []string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	for line := range strings.Lines(l.buf.String()) {
		if strings.Contains(line, "too large to store") {
			lines = append(lines, line)
		}
	}
	return lines
}

// newLargeAnswer is a background response whose finished answer is over the
// size limit of Redis by over bytes. Its record has ten minutes left.
func newLargeAnswer(t *testing.T, over int) (*backgroundReplicas, *largeLog) {
	t.Helper()
	g := newBackgroundReplicas(t)
	g.want("create on A", g.a, "POST", "/v1/responses", backgroundRequest, 200, "", "queued")
	if err := g.redis.PExpire(t.Context(), g.key, 10*time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	for _, s := range []*Server{g.a, g.b} {
		s.handlers.responsesStore.SetMaxPayloadBytes(len(finishedBackgroundAnswer) - over)
	}
	g.upstream.finish(nil)
	logs, old := &largeLog{}, slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	t.Cleanup(func() { slog.SetDefault(old) })
	return g, logs
}

// wantRecord checks the record, and that its remaining time was not renewed.
func (g *backgroundReplicas) wantRecord(when, pending, finished string, answered bool) {
	g.t.Helper()
	fields := g.record("resp_bg")
	if fields["pending"] != pending || fields["finished"] != finished || strings.Contains(fields["body"], "the answer") != answered {
		g.t.Errorf("%s the record is %v, want pending %q, finished %q, with the answer %v", when, fields, pending, finished, answered)
	}
	if left := g.redis.PTTL(g.t.Context(), g.key).Val(); left <= 9*time.Minute || left > 10*time.Minute {
		g.t.Errorf("%s the record has %s left, want what it had before", when, left)
	}
}

func TestLargeBackgroundAnswer_IsReturnedWholeAndNotStored(t *testing.T) {
	for _, tc := range []struct {
		name              string
		over              int
		pending, finished string
		stored            bool
		polls, logged     int
	}{
		{"one byte under the limit", -1, "0", "", true, 1, 0},
		{"at the limit", 0, "0", "", true, 1, 0},
		{"one byte over the limit", 1, "1", "1", false, 3, 1},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, logs := newLargeAnswer(t, tc.over)
			for _, s := range []*Server{g.b, g.a, g.b} {
				w := doReplicaHTTP(s, "GET", backgroundPath, g.keys[s], nil, nil)
				if w.Code != http.StatusOK || w.Body.String() != finishedBackgroundAnswer {
					t.Fatalf("GET: %d %s, want the whole answer", w.Code, w.Body)
				}
				g.wantRecord("after a GET", tc.pending, tc.finished, tc.stored)
			}
			if polls, _ := g.upstream.counts(); len(polls) != tc.polls {
				t.Errorf("the provider was asked %d times, want %d", len(polls), tc.polls)
			}
			lines := logs.lines()
			if len(lines) != tc.logged {
				t.Errorf("%d log lines for three GETs on two gateways, want %d: %q", len(lines), tc.logged, lines)
			}
			for _, line := range lines {
				if !strings.Contains(line, "level=WARN") || !strings.Contains(line, "response_id=resp_bg") || strings.Contains(line, "the answer") {
					t.Errorf("log line %q", line)
				}
			}
			g.want("continue", g.b, "POST", "/v1/responses", `{"model":"gpt-4o","input":"more","previous_response_id":"resp_bg"}`, 200, "", "completed")
		})
	}
}

// An answer that is not final can be over the limit too.
func TestLargeBackgroundAnswer_IsNotFinishedWhileItRuns(t *testing.T) {
	g, logs := newLargeAnswer(t, len(finishedBackgroundAnswer)-1)
	g.upstream.mu.Lock()
	g.upstream.status = "in_progress"
	g.upstream.mu.Unlock()
	g.want("GET while it runs", g.b, "GET", backgroundPath, "", 200, "", "in_progress")
	g.wantRecord("while it runs", "1", "", false)
	if lines := logs.lines(); len(lines) != 0 {
		t.Errorf("logged %q", lines)
	}
}

func TestLargeBackgroundAnswer_IsCheckedOnEachRead(t *testing.T) {
	g, logs := newLargeAnswer(t, 1)
	unchecked := g.b.handlers.engine
	checked := pipeline.NewEngine(authplugin.New(g.b.keyStore, true), blockingOutputCheck{})

	g.b.handlers.engine = checked
	g.want("GET with a check that blocks", g.b, "GET", backgroundPath, "", 403, "content_blocked", "")
	g.wantRecord("after a refused answer", "1", "", false)
	if lines := logs.lines(); len(lines) != 0 {
		t.Errorf("a refused answer is logged as finished: %q", lines)
	}
	g.b.handlers.engine = unchecked
	g.want("GET without it", g.b, "GET", backgroundPath, "", 200, "", "completed")
	g.b.handlers.engine = checked
	g.want("GET with the check again", g.b, "GET", backgroundPath, "", 403, "content_blocked", "")
}

func TestLargeBackgroundAnswer_DeletedDuringAReadIsGone(t *testing.T) {
	for name, remove := range map[string]func(g *backgroundReplicas){
		"deleted": func(g *backgroundReplicas) { doReplicaHTTP(g.a, "DELETE", backgroundPath, g.keys[g.a], nil, nil) },
		"expired": func(g *backgroundReplicas) { g.redis.Del(context.Background(), g.key) },
	} {
		for size, over := range map[string]int{"small": 0, "large": 1} {
			t.Run(name+"/"+size, func(t *testing.T) {
				g, logs := newLargeAnswer(t, over)
				var after map[string]string
				g.upstream.finish(func() {
					remove(g)
					after = g.redis.HGetAll(context.Background(), g.key).Val()
				})
				g.want("GET that was running", g.b, "GET", backgroundPath, "", 404, "response_not_found", "")
				if now := g.redis.HGetAll(t.Context(), g.key).Val(); len(now) != len(after) || now["body"] != "" || now["finished"] != "" {
					t.Errorf("the read wrote to a removed record: %v, was %v", now, after)
				}
				g.want("a later GET", g.a, "GET", backgroundPath, "", 404, "response_not_found", "")
				if lines := logs.lines(); len(lines) != 0 {
					t.Errorf("logged %q", lines)
				}
			})
		}
	}
}

func TestLargeBackgroundAnswer_ReadsAtTheSameTimeAgree(t *testing.T) {
	g, logs := newLargeAnswer(t, 1)
	var arrived sync.WaitGroup
	arrived.Add(2)
	g.upstream.finish(func() { arrived.Done(); arrived.Wait() })
	var reads sync.WaitGroup
	for _, s := range []*Server{g.a, g.b} {
		reads.Go(func() {
			if w := doReplicaHTTP(s, "GET", backgroundPath, g.keys[s], nil, nil); w.Body.String() != finishedBackgroundAnswer {
				t.Errorf("GET: %d %s, want the whole answer", w.Code, w.Body)
			}
		})
	}
	reads.Wait()
	if lines := logs.lines(); len(lines) != 1 {
		t.Errorf("%d log lines, want 1: %q", len(lines), lines)
	}
}

// The mark on the record cannot be written, and the caller still gets the answer.
func TestLargeBackgroundAnswer_FullRedisStillReturnsIt(t *testing.T) {
	t.Setenv("TEST_REDIS_ADDR", ownRedis(t))
	g, _ := newLargeAnswer(t, 1)
	fillRedis(t, g.redis)
	g.want("GET of a large answer", g.b, "GET", backgroundPath, "", 200, "", "completed")
	g.wantRecord("in a full Redis", "1", "", false)
	g.b.handlers.responsesStore.SetMaxPayloadBytes(0)
	g.want("GET of one that must be stored", g.b, "GET", backgroundPath, "", 503, "store_unavailable", "")
}

func TestLargeBackgroundAnswer_ProviderNoLongerHasIt(t *testing.T) {
	g, _ := newLargeAnswer(t, 1)
	g.want("the first GET", g.b, "GET", backgroundPath, "", 200, "", "completed")
	g.upstream.mu.Lock()
	g.upstream.gone = true
	g.upstream.mu.Unlock()
	for _, s := range []*Server{g.b, g.a} {
		w := doReplicaHTTP(s, "GET", backgroundPath, g.keys[s], nil, nil)
		if w.Code != http.StatusNotFound || !strings.Contains(w.Body.String(), "Response with id 'resp_bg' not found.") {
			t.Errorf("GET: %d %s, want the provider's 404 and its text", w.Code, w.Body)
		}
	}
}

// uncalledPlugin stands for a plugin that logs, prices or counts a request.
type uncalledPlugin struct {
	t    *testing.T
	name string
}

func (p uncalledPlugin) Name() string  { return p.name }
func (p uncalledPlugin) Priority() int { return 1 }
func (p uncalledPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.t.Errorf("a GET ran the request stage of %s", p.name)
	return pipeline.ResultContinue()
}
func (p uncalledPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.t.Errorf("a GET ran the response stage of %s", p.name)
	return pipeline.ResultContinue()
}

func TestLargeBackgroundAnswer_ReadsAreNotLoggedOrPriced(t *testing.T) {
	g, _ := newLargeAnswer(t, 1)
	for _, s := range []*Server{g.a, g.b} {
		s.handlers.engine = pipeline.NewEngine(authplugin.New(s.keyStore, true), uncalledPlugin{t, "logging"}, uncalledPlugin{t, "cost"}, uncalledPlugin{t, "budget"})
	}
	for _, s := range []*Server{g.b, g.a, g.b} {
		g.want("GET", s, "GET", backgroundPath, "", 200, "", "completed")
	}
}
