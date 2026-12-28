package server

import (
	"bufio"
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An organization on credits has one call at a time that its balance does not
// cover. The next one can start as soon as the caller has the end of the last.

// uncoveredGateway serves limitModel over HTTP to an organization with $0.08. A
// call of uncoveredBody is held at $0.07 and can cost $0.10.
type uncoveredGateway struct {
	*managedTestGateway
	t      *testing.T
	url    string
	probes atomic.Int64
	during atomic.Int64 // attempts that were sent while the place was taken
}

func uncoveredBody(stream bool) string {
	return fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":1000,"messages":[{"role":"user","content":%q}]}`, limitModel, stream, strings.Repeat("7 ", 20_000))
}

// fileBody is a short call with a link to a file: its estimate is a small part of
// the most that it can cost.
func fileBody(stream bool) string {
	return fmt.Sprintf(`{"model":%q,"stream":%v,"max_tokens":100,"messages":[{"role":"user","content":[{"type":"file","file":{"file_data":"https://a.test/one-page.pdf"}}]}]}`, limitModel, stream)
}

func newUncoveredGateway(t *testing.T, fallbacks map[string][]string) *uncoveredGateway {
	g := &uncoveredGateway{managedTestGateway: newLimitGateway(t, ownKeyConfig(fallbacks)), t: t}
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream && !g.free() {
			g.during.Add(1)
		}
	}
	return g
}

func (g *uncoveredGateway) serve() {
	ts := httptest.NewServer(g.srv.httpServer.Handler)
	g.t.Cleanup(ts.Close)
	g.url = ts.URL
}

// free reports whether an uncovered call could start now.
func (g *uncoveredGateway) free() bool {
	id := fmt.Sprintf("probe-%d", g.probes.Add(1))
	res, err := g.ledger.Reserve(context.Background(), "org-m", id, 1, time.Minute, billing.ReserveNewUncovered)
	if err != nil || (res.Status != billing.ReserveOK && res.Status != billing.ReserveOneAtATime) {
		g.t.Errorf("probe: %+v, %v", res, err)
	}
	if res.Status == billing.ReserveOK {
		_, _ = g.ledger.Void(context.Background(), "org-m", id, billing.Settlement{OrgID: "org-m", RequestID: id})
	}
	return res.Status == billing.ReserveOK
}

// send makes one call and reads its answer up to its end or [DONE].
func (g *uncoveredGateway) send(ctx context.Context, stream bool, headers map[string]string) (status int, answer string) {
	return g.sendBody(ctx, uncoveredBody(stream), headers)
}

func (g *uncoveredGateway) sendBody(ctx context.Context, body string, headers map[string]string) (status int, answer string) {
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, g.url+"/v1/chat/completions", strings.NewReader(body))
	if err != nil {
		g.t.Error(err)
		return 0, ""
	}
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return 0, err.Error()
	}
	defer resp.Body.Close()
	var got strings.Builder
	for lines := bufio.NewReader(resp.Body); ; {
		line, err := lines.ReadString('\n')
		got.WriteString(line)
		if err != nil || strings.HasPrefix(line, "data: [DONE]") {
			return resp.StatusCode, got.String()
		}
	}
}

func TestEveryEndOfAnUncoveredCallGivesItsPlaceBack(t *testing.T) {
	drop := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
		_, _ = io.WriteString(w, "data: {")
		w.(http.Flusher).Flush()
		panic(http.ErrAbortHandler)
	})
	hang := func(g *uncoveredGateway, stream bool) <-chan struct{} {
		_, dispatched := atHoldHangingUpstream(g.managedTestGateway, g.managed, stream)
		return dispatched
	}
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name      string
			fallbacks map[string][]string
			arrange   func(g *uncoveredGateway)
			headers   map[string]string
			served    bool
		}{
			{name: "an answer", served: true},
			{name: "a provider's error", arrange: func(g *uncoveredGateway) { g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable) }},
			{name: "a fallback that answers", served: true, fallbacks: map[string][]string{limitModel: {limitCheapModel}},
				arrange: func(g *uncoveredGateway) { g.managed.failFor.Store(limitModel, http.StatusServiceUnavailable) }},
			{name: "a dropped connection", arrange: func(g *uncoveredGateway) {
				g.managed.responseWith.Store(&drop)
				g.managed.streamWith.Store(&drop)
			}},
			{name: "the caller's own timeout", headers: map[string]string{"x-agentcc-request-timeout": "300"},
				arrange: func(g *uncoveredGateway) { hang(g, stream) }},
		} {
			t.Run(tc.name, func(t *testing.T) {
				g := newUncoveredGateway(t, tc.fallbacks)
				g.serve()
				if tc.arrange != nil {
					tc.arrange(g)
				}
				for i := range 3 {
					g.ledger.SetMicros("org-m", 80_000)
					status, answer := g.send(context.Background(), stream, tc.headers)
					if (status == http.StatusOK && !strings.Contains(answer, `"error"`)) != tc.served || status == http.StatusPaymentRequired {
						t.Fatalf("call %d: HTTP %d %s", i, status, answer)
					}
					if !g.free() {
						t.Fatalf("call %d still has the place after its end", i)
					}
				}
				if g.during.Load() < 3 {
					t.Errorf("the place was taken during %d attempts, want each of 3 calls to have it", g.during.Load())
				}
			})
		}
		t.Run("a caller that left", func(t *testing.T) {
			g := newUncoveredGateway(t, nil)
			g.serve()
			dispatched := hang(g, stream)
			g.ledger.SetMicros("org-m", 80_000)
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			go cancelOnDispatch(dispatched, cancel)
			g.send(ctx, stream, nil)
			for end := time.Now().Add(5 * time.Second); !g.free(); time.Sleep(5 * time.Millisecond) {
				if time.Now().After(end) {
					t.Fatal("the place is still taken")
				}
			}
			if g.during.Load() != 1 {
				t.Errorf("the place was taken during %d attempts, want 1", g.during.Load())
			}
		})
	})
}

// A caller that sends one call right after the other is alone, so none waits for
// the one before it.
func TestCallerAloneNeverWaitsForItself(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		g := newUncoveredGateway(t, nil)
		g.serve()
		const calls = 60
		for i := range calls {
			g.ledger.SetMicros("org-m", 80_000)
			if status, answer := g.send(context.Background(), stream, nil); status != http.StatusOK {
				t.Fatalf("call %d: HTTP %d %s", i, status, answer)
			}
		}
		if g.during.Load() != calls {
			t.Errorf("%d of %d calls were uncovered", g.during.Load(), calls)
		}
	})
}

// A normal stop of the gateway cuts a stream that still runs. Its place is free
// when the listeners are closed, so the next gateway can use it.
func TestShutdownGivesThePlaceOfAnUncoveredStreamBack(t *testing.T) {
	g := newUncoveredGateway(t, nil)
	_, dispatched := atHoldHangingUpstream(g.managedTestGateway, g.managed, true)
	g.srv.shutdownCancelGrace = 200 * time.Millisecond
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = g.srv.httpServer.Serve(ln) }()
	g.url = "http://" + ln.Addr().String()
	g.ledger.SetMicros("org-m", 80_000)
	ended := make(chan string, 1)
	go func() {
		_, answer := g.send(context.Background(), true, nil)
		ended <- answer
	}()
	select {
	case <-dispatched:
	case <-time.After(5 * time.Second):
		t.Fatal("the upstream never got the call")
	}
	if g.free() {
		t.Fatal("the running stream does not have the place")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	_ = g.srv.Shutdown(ctx)
	if !g.free() {
		t.Error("the place is still taken after the stop")
	}
	if answer := <-ended; strings.Contains(answer, "[DONE]") {
		t.Errorf("the stream was not cut: %s", answer)
	}
}
