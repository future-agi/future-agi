package openai

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func TestTheDecisionClientHasTheSettingsOfTheEntry(t *testing.T) {
	s := httptest.NewTLSServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer s.Close()
	var calls, decisions int
	count := func(n *int) func(context.Context, string, string) (net.Conn, error) {
		return func(ctx context.Context, network, addr string) (net.Conn, error) {
			*n++
			return new(net.Dialer).DialContext(ctx, network, addr)
		}
	}
	p, err := New("entry", config.ProviderConfig{BaseURL: s.URL, SkipTLS: true, DialContext: count(&calls), DecisionDialContext: count(&decisions)})
	if err != nil {
		t.Fatal(err)
	}
	defer p.Close()
	for _, c := range []*http.Client{p.httpClient, p.decisionHTTPClient} {
		resp, err := c.Get(s.URL)
		if err != nil {
			t.Fatal(err)
		}
		_ = resp.Body.Close()
	}
	if calls != 1 || decisions != 1 {
		t.Errorf("%d connections for calls and %d for decisions, want one each", calls, decisions)
	}
	if p.decisionHTTPClient.Timeout != p.httpClient.Timeout || p.decisionHTTPClient.CheckRedirect == nil {
		t.Error("the decision client lost the timeout or the check of redirects")
	}
}
