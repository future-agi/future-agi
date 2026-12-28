package server

import (
	"context"
	"io"
	"net"
	"net/http"
	"net/http/httptrace"
	"strings"
	"testing"
	"time"
	_ "unsafe" // for go:linkname

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	_ "github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// fileClient loads the files that a request to Bedrock names. It connects to public
// addresses only, so a test cannot serve it a file.
//
//go:linkname fileClient github.com/futureagi/agentcc-gateway/internal/providers/bedrock.sharedDownloadClient
var fileClient *http.Client

type fileServer func(*http.Request) (length int64, body io.Reader, err error)

// RoundTrip tells the trace of the request what a connection does.
func (f fileServer) RoundTrip(r *http.Request) (*http.Response, error) {
	if trace := httptrace.ContextClientTrace(r.Context()); trace != nil {
		trace.GetConn(r.URL.Host)
		trace.WroteRequest(httptrace.WroteRequestInfo{})
	}
	length, body, err := f(r)
	if err != nil {
		return nil, err
	}
	return &http.Response{StatusCode: http.StatusOK, Header: http.Header{"Content-Type": {"image/png"}},
		ContentLength: length, Body: io.NopCloser(body), Request: r}, nil
}

// A file that a chat call names by address is loaded before the call. A call that ends
// before Bedrock has it is recorded as not sent, and does not count against Bedrock. One
// that Bedrock has and does not answer counts.
func TestACallThatEndsWhileItsFilesLoadIsNotSent(t *testing.T) {
	original := fileClient
	t.Cleanup(func() { fileClient = original })
	loading := make(chan struct{}, 9)
	hanging := fileServer(func(r *http.Request) (int64, io.Reader, error) {
		loading <- struct{}{}
		<-r.Context().Done()
		return 0, nil, r.Context().Err()
	})
	loads := fileServer(func(*http.Request) (int64, io.Reader, error) { return 6, strings.NewReader("a file"), nil })
	tooLarge := fileServer(func(*http.Request) (int64, io.Reader, error) { return 1 << 30, strings.NewReader(""), nil })

	for _, tc := range []struct {
		name    string
		files   fileServer
		leaves  bool          // the caller leaves during the download
		timeout time.Duration // of the gateway for the model
		whole   time.Duration // of the gateway for the request
		status  int           // 0 for a caller that left
		refused bool          // Bedrock refuses the connection
		silent  bool          // Bedrock gets the call and does not answer
	}{
		{name: "the caller leaves", files: hanging, leaves: true},
		{name: "the time of the call ends", files: hanging, timeout: 100 * time.Millisecond, status: http.StatusRequestTimeout},
		{name: "the time of the request ends", files: hanging, whole: 100 * time.Millisecond, status: http.StatusRequestTimeout},
		{name: "the files are too large", files: tooLarge, status: http.StatusRequestEntityTooLarge},
		{name: "Bedrock cannot be reached", files: loads, status: http.StatusBadGateway, refused: true},
		{name: "Bedrock does not answer", files: loads, timeout: time.Second, status: http.StatusGatewayTimeout, silent: true},
	} {
		for _, stream := range []string{"false", "true"} {
			t.Run(tc.name+", stream="+stream, func(t *testing.T) {
				fileClient = &http.Client{Transport: tc.files}
				window := &atHoldWindowProbe{}
				g := newManagedTestGatewayWith(t, cardOptIn(), managedGatewayOptions{extraPlugins: []pipeline.Plugin{window}, configure: func(c *config.Config) {
					p := c.Providers["openrouter"]
					p.APIFormat = "bedrock"
					p.AWSRegion, p.AWSAccessKeyID, p.AWSSecretAccessKey = "us-east-1", "a", "b"
					if tc.refused {
						p.DialContext = func(context.Context, string, string) (net.Conn, error) { return nil, io.ErrClosedPipe }
					}
					if tc.silent {
						p.DialContext = func(context.Context, string, string) (net.Conn, error) {
							conn, bedrock := net.Pipe()
							go func() { _, _ = io.Copy(io.Discard, bedrock) }()
							return conn, nil
						}
					}
					c.Providers["openrouter"] = p
					if tc.whole > 0 {
						c.Server.DefaultRequestTimeout = tc.whole
					}
					c.Routing.CircuitBreaker = config.CircuitBreakerConfig{Enabled: true, GateDirectCalls: true, FailureThreshold: 1, Cooldown: time.Hour}
					if tc.timeout > 0 {
						c.Routing.ModelTimeouts = map[string]time.Duration{"anthropic/claude-sonnet-5.5": tc.timeout}
					}
				}})
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				model := routing.NewModelHealth()
				g.srv.handlers.SetInjectedDeps(InjectedDeps{ModelHealth: model})
				ctx, leave := context.WithCancel(context.Background())
				defer leave()
				if tc.leaves {
					go cancelOnDispatch(loading, leave)
				}

				w := atHoldChat(ctx, g, `{"model":"anthropic/claude-sonnet-5.5","max_tokens":4096,"stream":`+stream+`,"messages":[{"role":"user","content":[`+
					`{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"https://files.example/a.png"}}]}]}`, nil)

				// The time of the model counts as the time of the request too. For a stream these
				// are two clocks, and either can end first.
				modelFirst := stream == "true" && tc.status == http.StatusRequestTimeout && tc.timeout > 0 && w.Code == http.StatusGatewayTimeout
				if tc.status != 0 && w.Code != tc.status && !modelFirst {
					t.Errorf("status %d, want %d: %s", w.Code, tc.status, w.Body)
				}
				if obs := window.observations(); !tc.silent && (len(obs) != 1 || obs[0].unreadable != "" || obs[0].settled != 0) {
					t.Errorf("recorded as %+v, want one call that was not sent", obs)
				}
				for _, rec := range g.outbox("org-m") {
					if rec["kind"] == "spend" && !tc.silent {
						t.Errorf("recorded as sent: %v", rec)
					}
				}
				acct, err := g.ledger.Account(context.Background(), "org-m")
				if err != nil {
					t.Fatal(err)
				}
				if !tc.silent && (acct.SpentMicros != 0 || acct.HeldMicros != 0) {
					t.Errorf("account spent=%d held=%d, want neither", acct.SpentMicros, acct.HeldMicros)
				}
				failures, circuit := 0, routing.StateClosed
				if tc.refused || tc.silent {
					failures, circuit = 1, routing.StateOpen
				}
				if got := g.srv.handlers.healthMonitor.CircuitBreakerRegistry().Get("openrouter").State(); got != circuit {
					t.Errorf("the circuit is %v, want %v", got, circuit)
				}
				if n := g.srv.handlers.healthMonitor.GetHealth("openrouter").ErrorCount; int(n) != failures {
					t.Errorf("%d failures count for the provider, want %d", n, failures)
				}
				if n := model.Snapshot("openrouter", "anthropic/claude-sonnet-5.5").N; int(n) != failures {
					t.Errorf("%d failures count for the model, want %d", n, failures)
				}
				if n := g.managed.calls(); n != 0 {
					t.Errorf("Bedrock got %d calls", n)
				}
			})
		}
	}
}

// The time limit of one attempt gives its own error. It still says whether the attempt
// was sent.
func TestTheTimeOfAnAttemptSaysWhetherItWasSent(t *testing.T) {
	attempt, cancel := context.WithTimeout(t.Context(), 0)
	defer cancel()
	for err, want := range map[error]bool{models.ErrEndedBeforeSend(attempt): true, context.DeadlineExceeded: false} {
		got := wrapAttemptTimeout(t.Context(), attempt, err)
		if timeout, ok := got.(*models.APIError); !ok || timeout.Status != http.StatusGatewayTimeout || models.NotSent(got) != want {
			t.Errorf("%v became %v, not sent = %t; want %t", err, got, models.NotSent(got), want)
		}
	}
}
