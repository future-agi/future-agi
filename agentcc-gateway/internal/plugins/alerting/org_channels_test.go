package alerting

import (
	"context"
	"log"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// refusedSends counts, by channel name, the "alert send failed" log records
// whose error is an address refusal.
type refusedSends struct {
	mu      sync.Mutex
	refused map[string]int
}

func (h *refusedSends) Enabled(context.Context, slog.Level) bool { return true }

func (h *refusedSends) Handle(_ context.Context, r slog.Record) error {
	if r.Message != "alert send failed" {
		return nil
	}
	var channel, errText string
	r.Attrs(func(a slog.Attr) bool {
		switch a.Key {
		case "channel":
			channel = a.Value.String()
		case "error":
			errText = a.Value.String()
		}
		return true
	})
	if strings.Contains(errText, "not allowed") || strings.Contains(errText, "egress refused") {
		h.mu.Lock()
		h.refused[channel]++
		h.mu.Unlock()
	}
	return nil
}

func (h *refusedSends) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *refusedSends) WithGroup(string) slog.Handler      { return h }

func (h *refusedSends) take() map[string]int {
	h.mu.Lock()
	defer h.mu.Unlock()
	got := h.refused
	h.refused = map[string]int{}
	return got
}

func TestOrgChannelsRefuseInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	defer local.Close()

	// The refusals are only logged, so the log shows that the rule fired and
	// every channel was built and refused.
	// slog.SetDefault also redirects the log package, so restore that too.
	logs := &refusedSends{refused: map[string]int{}}
	orig, origWriter, origFlags := slog.Default(), log.Writer(), log.Flags()
	slog.SetDefault(slog.New(logs))
	t.Cleanup(func() {
		slog.SetDefault(orig)
		log.SetOutput(origWriter)
		log.SetFlags(origFlags)
	})

	for _, allowPrivate := range []bool{false, true} {
		_ = allowPrivate
		p := New(nil, false, nil, nil)
		mgr := p.getOrgManager("org-a", &tenant.AlertingConfig{
			Enabled: true,
			Rules: []*tenant.AlertRuleConfig{{
				Name:      "any-request",
				Metric:    "request_count",
				Condition: ">=",
				Threshold: 1,
				Channels:  []string{"hook", "slack", "meta"},
			}},
			Channels: []*tenant.AlertChannelConfig{
				{Name: "hook", Type: "webhook", URL: local.URL},
				{Name: "slack", Type: "slack", URL: local.URL},
				{Name: "meta", Type: "webhook", URL: "http://169.254.169.254/latest/meta-data/"},
			},
		})
		mgr.Record("request_count", 1)
		mgr.Evaluate()

		got := logs.take()
		for _, name := range []string{"hook", "slack", "meta"} {
			if got[name] != 1 {
				t.Errorf("allowPrivate=%v: channel %s refused %d sends, want 1 (refusals: %v)", allowPrivate, name, got[name], got)
			}
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d alert requests, want 0", n)
	}
}
