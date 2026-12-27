package server

import (
	"bufio"
	"context"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	creditsplugin "github.com/futureagi/agentcc-gateway/internal/plugins/credits"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// onRedis moves g's credits to Redis, or skips the test without one.
func (g *uncoveredGateway) onRedis() {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		g.t.Skip("TEST_REDIS_ADDR unset")
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, Timeout: time.Second})
	if err != nil {
		g.t.Fatal(err)
	}
	g.t.Cleanup(func() { client.Close() })
	g.ledger = creditsplugin.NewOrgLedger(redisstate.NewManagedCreditStore(client, fmt.Sprintf("test:gap:%s:%d:", g.t.Name(), time.Now().UnixNano())))
	g.credits.SetOrgLedger(g.ledger, true)
}

// sendUntil makes one call and stops where the caller stops: at a line with stop,
// or, with cancel, when the provider has the call.
func (g *uncoveredGateway) sendUntil(stream bool, stop string, dispatched <-chan struct{}) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	if !stream {
		go cancelOnDispatch(dispatched, cancel)
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, g.url+"/v1/chat/completions", strings.NewReader(fileBody(stream)))
	if err != nil {
		g.t.Fatal(err)
	}
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return
	}
	g.t.Cleanup(func() { resp.Body.Close() })
	for lines := bufio.NewReader(resp.Body); ; {
		line, err := lines.ReadString('\n')
		if strings.Contains(line, stop) {
			return
		}
		if err != nil {
			g.t.Fatalf("the answer ended before %q: %v", stop, err)
		}
	}
}

// A caller that is alone and sends its next call at once, after it cancels one or
// after the error event of a stream, is not refused for the one before. That one is
// not settled yet when the next arrives.
func TestNextCallAtOnceIsNotRefusedForTheLastOne(t *testing.T) {
	drop := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = fmt.Fprintf(w, `data: {"id":"c1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"role":"assistant","content":"part"}}]}`+"\n\n", model)
		w.(http.Flusher).Flush()
		time.Sleep(2 * time.Millisecond)
		panic(http.ErrAbortHandler)
	})
	const rounds = 20
	for _, store := range []string{"memory", "redisstate"} {
		for _, tc := range []struct {
			name, stop string
			stream     bool
		}{
			{"a canceled call", "", false},
			{"a canceled stream", "partial answer", true},
			{"the error event", `"error"`, true},
		} {
			// The estimate of fileBody is 2,672 and its most 481,978. More credit can
			// arrive during the first call: its most fits then, but not beside that call.
			for name, topUp := range map[string]int64{"some estimates": 0, "its most, but not beside the last": 480_700} {
				t.Run(store+"/"+tc.name+"/"+name, func(t *testing.T) {
					g := newUncoveredGateway(t, nil)
					if store == "redisstate" {
						g.onRedis()
					}
					g.credits.SetOrgLedger(creditsplugin.NewOrgLedger(slowToSettle{g.ledger.Ledger()}), true)
					g.serve()
					for i := range rounds {
						g.ledger.SetMicros("org-m", 200_000)
						var dispatched <-chan struct{}
						if tc.stop == `"error"` {
							g.managed.streamWith.Store(&drop)
						} else {
							_, dispatched = atHoldHangingUpstream(g.managedTestGateway, g.managed, tc.stream)
						}
						g.sendUntil(tc.stream, tc.stop, dispatched)
						g.managed.streamWith.Store(nil)
						g.managed.responseWith.Store(nil)
						if topUp > 0 {
							g.ledger.SetMicros("org-m", topUp)
						}
						if status, answer := g.sendBody(context.Background(), fileBody(tc.stream), nil); status != http.StatusOK {
							t.Fatalf("round %d: HTTP %d %s", i, status, answer)
						}
					}
				})
			}
		}
	}
}

// slowToSettle needs a moment to end a call, as a ledger behind a network does.
type slowToSettle struct{ billing.Ledger }

func (l slowToSettle) Settle(ctx context.Context, org, id string, rec billing.Settlement) (billing.SettleResult, error) {
	time.Sleep(15 * time.Millisecond)
	return l.Ledger.Settle(ctx, org, id, rec)
}

func (l slowToSettle) Void(ctx context.Context, org, id string, rec billing.Settlement) (billing.SettleResult, error) {
	time.Sleep(15 * time.Millisecond)
	return l.Ledger.Void(ctx, org, id, rec)
}

// Beside a call that goes on, the next one gets its 402 when the wait is over. It
// is one refusal, in the log too.
func TestCallBesideALongOneIsRefusedOnce(t *testing.T) {
	var logs lockedAsyncLogBuffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	defer slog.SetDefault(previous)
	g := newUncoveredGateway(t, nil)
	g.serve()
	_, dispatched := atHoldHangingUpstream(g.managedTestGateway, g.managed, true)
	g.ledger.SetMicros("org-m", 200_000)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go g.sendBody(ctx, fileBody(true), nil)
	<-dispatched
	start := time.Now()
	status, answer := g.sendBody(context.Background(), fileBody(true), nil)
	if took := time.Since(start); status != http.StatusPaymentRequired || !strings.Contains(answer, "agentcc_in_flight") || took < 200*time.Millisecond {
		t.Errorf("HTTP %d after %v: %s", status, took, answer)
	}
	var refusals []string
	for line := range strings.Lines(logs.String()) {
		if strings.Contains(line, "pre-plugin error") {
			refusals = append(refusals, line)
		}
	}
	if len(refusals) != 1 {
		t.Fatalf("%d refusals in the log, want 1", len(refusals))
	}
	_, id, _ := strings.Cut(refusals[0], "request_id=")
	id, _, _ = strings.Cut(id, " ")
	for line := range strings.Lines(logs.String()) {
		if strings.Contains(line, id) && strings.Contains(line, "managed credits") {
			t.Errorf("a try has its own line: %s", line)
		}
	}
}

// The wait is inside the call: it ends when the caller leaves, at the time limit
// that the caller set, and at a stop of the gateway.
func TestWaitForAPlaceEndsWithTheCall(t *testing.T) {
	for _, stream := range []bool{false, true} {
		for _, end := range []string{"the caller leaves", "the time limit", "a stop"} {
			t.Run(fmt.Sprintf("%s, stream %v", end, stream), func(t *testing.T) {
				g := newUncoveredGateway(t, nil)
				g.srv.shutdownCancelGrace = 20 * time.Millisecond
				ln, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				go func() { _ = g.srv.httpServer.Serve(ln) }()
				t.Cleanup(func() { _ = g.srv.httpServer.Close() })
				g.url = "http://" + ln.Addr().String()
				g.ledger.SetMicros("org-m", 200_000)
				l := &refusingLedger{Ledger: g.ledger.Ledger(), waiting: make(chan struct{})}
				g.credits.SetOrgLedger(creditsplugin.NewOrgLedger(l), true)

				ctx, leave := context.WithCancel(context.Background())
				defer leave()
				headers := map[string]string{}
				if end == "the time limit" {
					headers["x-agentcc-request-timeout"] = "30"
				}
				ended := make(chan struct{})
				go func() {
					defer close(ended)
					g.sendBody(ctx, fileBody(stream), headers)
				}()
				<-l.waiting
				switch end {
				case "the caller leaves":
					leave()
				case "a stop":
					grace, cancel := context.WithTimeout(context.Background(), 10*time.Millisecond)
					defer cancel()
					_ = g.srv.Shutdown(grace)
				}
				<-ended
				time.Sleep(600 * time.Millisecond)      // longer than any wait
				if asked := l.asked.Load(); asked > 5 { // a full wait asks 7 times
					t.Errorf("the call asked %d times", asked)
				}
				if acct, err := g.ledger.Account(context.Background(), "org-m"); err != nil || acct.HeldMicros != 0 {
					t.Errorf("held %d, %v", acct.HeldMicros, err)
				}
			})
		}
	}
}

// refusingLedger refuses every uncovered hold, as beside another call.
type refusingLedger struct {
	billing.Ledger
	asked   atomic.Int64
	waiting chan struct{}
}

func (l *refusingLedger) Reserve(ctx context.Context, org, id string, micros int64, ttl time.Duration, mode billing.ReserveMode) (billing.ReserveResult, error) {
	if _, uncovered := mode.Split(); !uncovered {
		return l.Ledger.Reserve(ctx, org, id, micros, ttl, mode)
	}
	if l.asked.Add(1) == 1 {
		close(l.waiting)
	}
	acct, err := l.Account(ctx, org)
	return billing.ReserveResult{Status: billing.ReserveOneAtATime, Account: acct}, err
}
