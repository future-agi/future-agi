package alerting

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// A channel whose url answers with a redirect fails the send and never sends
// the alert, or the channel's headers, to the redirect's target, with or
// without a transport of its own.
func TestChannelsNeverFollowARedirect(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(target.Close)
	origin := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, target.URL, http.StatusTemporaryRedirect)
	}))
	t.Cleanup(origin.Close)
	alert := Alert{Name: "synthetic", Metric: "request_count", Value: 1, Threshold: 1, Condition: ">="}
	headers := map[string]string{"Authorization": "Bearer synthetic-token"}

	channels := map[string]func() transportChannel{
		"webhook": func() transportChannel { return NewWebhookChannel(origin.URL, headers) },
		"slack":   func() transportChannel { return NewSlackChannel(origin.URL) },
	}
	for name, build := range channels {
		withTransport := build()
		withTransport.UseTransport(http.DefaultTransport)
		for _, c := range []transportChannel{build(), withTransport} {
			err := c.Send(alert)
			if !errors.Is(err, netguard.ErrRedirectRefused) {
				t.Errorf("%s: Send = %v, want netguard.ErrRedirectRefused", name, err)
			}
			if n := hits.Swap(0); n != 0 {
				t.Errorf("%s: redirect target got %d requests, want 0", name, n)
			}
		}
	}
}
