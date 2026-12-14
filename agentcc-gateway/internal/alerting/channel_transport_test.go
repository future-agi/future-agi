package alerting

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/netguard"
)

// transportChannel is a channel whose requests can go through a given
// transport.
type transportChannel interface {
	Channel
	UseTransport(http.RoundTripper)
}

// Without UseTransport a channel reaches a local server; with the netguard
// transport the same send is refused before anything is sent.
func TestChannelsSendThroughTheGivenTransport(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(local.Close)
	alert := Alert{Name: "synthetic", Metric: "request_count", Value: 1, Threshold: 1, Condition: ">="}

	channels := map[string]func() transportChannel{
		"webhook": func() transportChannel { return NewWebhookChannel(local.URL, nil) },
		"slack":   func() transportChannel { return NewSlackChannel(local.URL) },
	}
	for name, build := range channels {
		if err := build().Send(alert); err != nil {
			t.Fatalf("%s without UseTransport: Send = %v, want nil", name, err)
		}
		if n := hits.Swap(0); n != 1 {
			t.Fatalf("%s without UseTransport: server got %d requests, want 1", name, n)
		}

		c := build()
		c.UseTransport(netguard.Transport(false))
		err := c.Send(alert)
		var blocked *netguard.BlockedError
		if !errors.As(err, &blocked) {
			t.Errorf("%s with the netguard transport: Send = %v, want a *netguard.BlockedError", name, err)
		}
		if n := hits.Swap(0); n != 0 {
			t.Errorf("%s with the netguard transport: server got %d requests, want 0", name, n)
		}
	}
}
