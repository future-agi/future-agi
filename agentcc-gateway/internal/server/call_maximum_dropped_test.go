package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/http/httptrace"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
)

// A provider that takes a call and drops it without an answer.

// A drop after dropShort is "at once" and one after dropHeld is not: closedConnFails
// is between them, with time to spare for a busy machine.
const (
	dropShort = 300 * time.Millisecond
	dropHeld  = 1500 * time.Millisecond
)

// dropPlan is how an upstream drops a call, and what an adapter that sends it
// again gets.
type dropPlan struct {
	claude bool          // Anthropic, whose adapter does not send again
	fresh  bool          // no call before it left a connection
	held   time.Duration // from the end of the request to the drop
	again  string        // "" (a new connection), "refused", "late" (refused after dropHeld)
}

// droppingUpstream answers the call that leaves a connection, and drops the others.
type droppingUpstream struct {
	dropPlan
	calls atomic.Int32
}

// creditsAPI is an adapter without a repeat in the place of the credits provider.
type creditsAPI struct{ providers.Provider }

func (creditsAPI) IsOpenRouter() bool { return true }

func (d *droppingUpstream) dial(ctx context.Context, network, addr string) (net.Conn, error) {
	if d.calls.Load() == 0 || d.again == "" {
		return (&net.Dialer{}).DialContext(ctx, network, addr)
	}
	if d.again == "late" {
		time.Sleep(dropHeld)
	}
	return nil, &net.OpError{Op: "dial", Net: network, Err: syscall.ECONNREFUSED}
}

func (d *droppingUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	_, _ = io.ReadAll(r.Body)
	if d.calls.Add(1) == 1 && !d.fresh {
		makerAnswer(w, d.claude, false, 1)
		return
	}
	time.Sleep(d.held)
	panic(http.ErrAbortHandler)
}

// makerAnswer is an answer of out tokens in the format of Anthropic or OpenAI.
func makerAnswer(w http.ResponseWriter, claude, stream bool, out int) {
	w.Header().Set("Content-Type", "application/json")
	if stream {
		w.Header().Set("Content-Type", "text/event-stream")
	}
	switch {
	case claude && stream:
		for _, e := range [][2]string{
			{"message_start", `{"type":"message_start","message":{"id":"m","type":"message","role":"assistant","model":"m","content":[],"usage":{"input_tokens":8,"output_tokens":1}}}`},
			{"content_block_start", `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`},
			{"content_block_delta", `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}`},
			{"content_block_stop", `{"type":"content_block_stop","index":0}`},
			{"message_delta", fmt.Sprintf(`{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":%d}}`, out)},
			{"message_stop", `{"type":"message_stop"}`},
		} {
			_, _ = fmt.Fprintf(w, "event: %s\ndata: %s\n\n", e[0], e[1])
		}
	case claude:
		_, _ = fmt.Fprintf(w, `{"id":"m","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":8,"output_tokens":%d}}`, out)
	default:
		_, _ = fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":%d,"total_tokens":%d}}`, out, out+8)
	}
}

// An attempt that ended without an answer was taken by the provider when it was
// written on a new connection, or on a kept one that did not fail at once. The wait
// for the connection of a repeat is not time at the provider. Credits charge it once,
// and the maximum counts it by the same mark.
func TestAnAttemptThatWasDroppedCountsWhenTheProviderTookIt(t *testing.T) {
	const once = 7917 // micros: 8 tokens in and 300 out at $5 and $25 a million, with the fee
	for _, tc := range []struct {
		name  string
		plan  dropPlan
		calls int32 // that reached the provider
		taken bool
	}{
		{"kept, at once, no connection for the repeat", dropPlan{again: "refused"}, 1, false},
		{"kept, short, no connection for the repeat", dropPlan{held: dropShort, again: "refused"}, 1, false},
		{"kept, held, no connection for the repeat", dropPlan{held: dropHeld, again: "refused"}, 1, true},
		{"new, short, no connection for the repeat", dropPlan{fresh: true, held: dropShort, again: "refused"}, 1, true},
		{"kept, at once, the repeat waits and gets no connection", dropPlan{again: "late"}, 1, false},
		{"kept, at once, the repeat is dropped too", dropPlan{}, 2, true},
		{"no repeat, kept, at once", dropPlan{claude: true}, 1, false},
		{"no repeat, kept, held", dropPlan{claude: true, held: dropHeld}, 1, true},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.name, stream), func(t *testing.T) {
				t.Parallel()
				up := &droppingUpstream{dropPlan: tc.plan}
				tap := httptest.NewServer(up)
				defer tap.Close()
				pc := config.ProviderConfig{BaseURL: tap.URL, APIKey: "dummy", APIFormat: "openai", Type: "openrouter", DialContext: up.dial}
				var p providers.Provider
				var err error
				if tc.plan.claude {
					p, err = anthropic.New("openrouter", pc)
					p = creditsAPI{p}
				} else {
					p, err = openai.New("openrouter", pc)
				}
				if err != nil {
					t.Fatal(err)
				}
				seen := &attemptsCapture{}
				g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{seen}})
				g.srv.handlers.registry.RegisterProvider("openrouter", p, nil)
				g.grant(t, "org-m", plentyMicros)
				before, answered := int64(0), int32(0)
				if !tc.plan.fresh {
					if w := g.chat(t, limitBody(sureDear, `,"max_tokens":300`, false), nil); w.Code != http.StatusOK {
						t.Fatalf("the first call: HTTP %d %s", w.Code, w.Body)
					}
					before, answered = g.account(t, "org-m").SpentMicros, 1
				}
				var held atomic.Int64
				g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
					if hook == hookRewriteUpstream {
						held.Store(g.account(t, "org-m").HeldMicros)
					}
				}
				w := g.chat(t, limitBody(sureDear, `,"max_tokens":300`, stream), nil)
				after := g.account(t, "org-m")
				if n := up.calls.Load() - answered; w.Code == http.StatusOK || n != tc.calls {
					t.Fatalf("HTTP %d after %d calls, want a call that fails after %d", w.Code, n, tc.calls)
				}
				want := int64(0)
				if tc.taken {
					want = once
				}
				if charged := after.SpentMicros - before; held.Load() == 0 || charged != want || after.HeldMicros != 0 {
					t.Errorf("charged %d, held %d in the call and %d after it, want a charge of %d", charged, held.Load(), after.HeldMicros, want)
				}
				if a := seen.attempts; len(a) != 1 || a[0].Unanswered != tc.taken || a[0].DispatchedWithoutUsage != tc.taken {
					t.Errorf("attempts %+v, want one, marked as taken: %v", a, tc.taken)
				}
			})
		}
	}
}

// Each send counts by its own connection, and a later send does not take back that an
// earlier one was at the provider. An answer that began says that the request was sent,
// also when the connection broke before the gateway saw the end of its own write.
func TestEachSendCountsByItsOwnConnection(t *testing.T) {
	type send struct {
		noConn, reused, unwritten, answered bool
		work                                time.Duration
	}
	none, fresh, kept := send{noConn: true}, send{}, send{reused: true}
	for _, tc := range []struct {
		name  string
		sends []send
		want  bool
	}{
		{"new", []send{fresh}, true},
		{"new, not written", []send{{unwritten: true}}, false},
		{"new, not written, an answer began", []send{{unwritten: true, answered: true}}, true},
		{"kept, at once", []send{kept}, false},
		{"kept, an answer began", []send{{reused: true, answered: true}}, true},
		{"kept, not written, an answer began", []send{{reused: true, unwritten: true, answered: true}}, true},
		{"kept, at once; then new", []send{kept, fresh}, true},
		{"kept, at once; then new, not written", []send{kept, {unwritten: true}}, false},
		{"kept, at once; then no connection", []send{kept, none}, false},
		{"kept, at once; then kept, at once", []send{kept, kept}, false},
		{"kept, held; then kept, at once", []send{{reused: true, work: dropHeld}, kept}, true},
		{"new, at once; then no connection", []send{fresh, none}, true},
		{"new, at once; then kept, at once", []send{fresh, kept}, true},
		{"new, short; then kept, at once", []send{{work: dropShort}, kept}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			t.Parallel()
			var d dispatchTrace
			hooks := httptrace.ContextClientTrace(d.trace(context.Background()))
			for _, s := range tc.sends {
				hooks.GetConn("host:443")
				if s.noConn {
					continue
				}
				hooks.GotConn(httptrace.GotConnInfo{Reused: s.reused})
				var err error
				if s.unwritten {
					err = io.ErrClosedPipe
				}
				hooks.WroteRequest(httptrace.WroteRequestInfo{Err: err})
				time.Sleep(s.work)
				if s.answered {
					hooks.GotFirstResponseByte()
				}
			}
			if got := d.unanswered(context.Background(), io.ErrUnexpectedEOF); got != tc.want {
				t.Errorf("counts %v, want %v", got, tc.want)
			}
			if d.unanswered(context.Background(), nil) {
				t.Error("an attempt without an error counts")
			}
		})
	}
}

// The attempt after one that the provider held and dropped gets what the maximum has
// left, on a retry and on a dearer fallback.
func TestACallAfterADropOnAKeptConnectionStaysUnderTheMaximum(t *testing.T) {
	for _, tc := range []struct {
		event   string
		maximum float64 // the first attempt can cost $0.0046
	}{{"retry", 0.007}, {"fallback", 0.0135}} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%v", tc.event, stream), func(t *testing.T) {
				t.Parallel()
				var mu sync.Mutex
				var limits []int
				var billed float64
				tap := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					var req struct {
						Model     string `json:"model"`
						MaxTokens int    `json:"max_tokens"`
						Stream    bool   `json:"stream"`
					}
					if r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&req) != nil {
						return
					}
					mu.Lock()
					limits = append(limits, req.MaxTokens)
					billed += (8*maxPrice[req.Model][0] + float64(req.MaxTokens)*maxPrice[req.Model][1]) / 1e6
					n := len(limits)
					mu.Unlock()
					if n == 2 {
						time.Sleep(dropHeld)
						panic(http.ErrAbortHandler)
					}
					makerAnswer(w, true, req.Stream, req.MaxTokens)
				}))
				defer tap.Close()
				o := maxOptions{}
				if tc.event == "retry" {
					o.retries = 1
				} else {
					o.fallbacks = map[string][]string{"gpt-cheap": {"gpt-dear"}}
				}
				srv := newMaxGateway(t, startBillingUpstream(t), o)
				p, err := anthropic.New("openai", config.ProviderConfig{BaseURL: tap.URL, APIKey: "dummy"})
				if err != nil {
					t.Fatal(err)
				}
				srv.handlers.registry.RegisterProvider("openai", makersAPI{p, "anthropic"}, []string{"gpt-cheap", "gpt-dear"})
				if w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":1000`, false)); w.Code != http.StatusOK {
					t.Fatalf("the first call: HTTP %d %s", w.Code, w.Body)
				}
				mu.Lock()
				billed = 0
				mu.Unlock()
				w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":1000`, stream), maxCostHdr, usdHeader(tc.maximum))
				mu.Lock()
				defer mu.Unlock()
				t.Logf("HTTP %d, limits %v, billed $%.6f of $%g", w.Code, limits, billed, tc.maximum)
				if w.Code != http.StatusOK || len(limits) != 3 || limits[2] < 256 || billed > tc.maximum {
					t.Errorf("HTTP %d, limits %v, billed $%.6f, want one more attempt and at most $%g: %s", w.Code, limits, billed, tc.maximum, w.Body)
				}
			})
		}
	}
}
