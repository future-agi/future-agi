package netguard

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
)

func TestTransportRefusesInternalAddresses(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(local.Close)

	builders := map[string]func(bool) *http.Transport{
		"Transport":       Transport,
		"SharedTransport": SharedTransport,
	}
	for name, build := range builders {
		for _, allowPrivate := range []bool{false, true} {
			for _, target := range []string{local.URL, "http://169.254.169.254/latest/meta-data/", "http://metadata.google.internal/"} {
				client := &http.Client{Transport: build(allowPrivate)}
				resp, err := client.Get(target)
				if err == nil {
					resp.Body.Close()
					t.Fatalf("%s(%v): GET %s succeeded, want it refused", name, allowPrivate, target)
				}
				var blocked *BlockedError
				if !errors.As(err, &blocked) {
					t.Errorf("%s(%v): GET %s error = %v, want a *BlockedError", name, allowPrivate, target, err)
				}
				if !strings.Contains(err.Error(), "not allowed") {
					t.Errorf("%s(%v): GET %s error = %q", name, allowPrivate, target, err)
				}
			}
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

// Each of the transport's two checks is in place on its own: the dialer
// refuses a loopback address, and the proxy pick refuses a loopback
// destination. A copy of http.DefaultTransport does neither.
func TestTransportWiresBothChecks(t *testing.T) {
	local := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	t.Cleanup(local.Close)
	tr := Transport(false)
	var blocked *BlockedError

	conn, err := tr.DialContext(context.Background(), "tcp", local.Listener.Addr().String())
	if err == nil {
		conn.Close()
		t.Fatal("DialContext connected to the loopback server, want it refused")
	}
	if !errors.As(err, &blocked) {
		t.Errorf("DialContext error = %v, want a *BlockedError", err)
	}

	req, err := http.NewRequest(http.MethodGet, local.URL, nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tr.Proxy(req); !errors.As(err, &blocked) {
		t.Errorf("Proxy(%s) error = %v, want a *BlockedError", local.URL, err)
	}
}

// localhostURL is the loopback server's URL with its host written as
// localhost, a name the stubbed lookup can answer with a public address.
func localhostURL(t *testing.T, s *httptest.Server) string {
	t.Helper()
	_, port, err := net.SplitHostPort(s.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	return "http://" + net.JoinHostPort("localhost", port) + "/"
}

// A host that passes the check made when the proxy is picked, but connects to
// a loopback address, is refused by the check on the address dialled. The
// lookup the pick makes is stubbed to answer with a public address, while the
// dialer resolves localhost itself; net/http never sends localhost through a
// proxy, so the connection is direct.
func TestTransportChecksTheAddressDialled(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(local.Close)
	stubLookup(t, map[string][]string{"localhost": {"203.0.113.10"}})
	target := localhostURL(t, local)

	for _, allowPrivate := range []bool{false, true} {
		transport := Transport(allowPrivate)
		t.Cleanup(transport.CloseIdleConnections)
		client := &http.Client{Transport: transport}
		resp, err := client.Get(target)
		if err == nil {
			resp.Body.Close()
			t.Fatalf("allowPrivate=%v: GET %s succeeded, want it refused", allowPrivate, target)
		}
		var blocked *BlockedError
		if !errors.As(err, &blocked) || blocked.Class != Loopback {
			t.Errorf("allowPrivate=%v: GET %s error = %v, want a loopback *BlockedError", allowPrivate, target, err)
		}
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

// A redirect is a new request on the same transport: a public destination
// that redirects to a host connecting to loopback is refused when that host
// is dialled.
func TestProxiedChecksTheAddressDialledAfterARedirect(t *testing.T) {
	var hits atomic.Int32
	local := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
	}))
	t.Cleanup(local.Close)
	redirectTo := localhostURL(t, local)

	// The proxy answers the public destination with a redirect.
	var asked atomic.Int32
	proxy := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked.Add(1)
		http.Redirect(w, r, redirectTo, http.StatusFound)
	}))
	t.Cleanup(proxy.Close)
	proxyURL, err := url.Parse(proxy.URL)
	if err != nil {
		t.Fatal(err)
	}
	stubLookup(t, map[string][]string{
		"public.example": {"203.0.113.7"},
		"localhost":      {"203.0.113.10"},
	})
	// localhost goes direct, as net/http's own proxy function sends it.
	client := proxiedClient(t, false, func(req *http.Request) (*url.URL, error) {
		if req.URL.Hostname() == "localhost" {
			return nil, nil
		}
		return proxyURL, nil
	})

	resp, err := client.Get("http://public.example/")
	if err == nil {
		resp.Body.Close()
		t.Fatalf("redirect to %s: status %d, want refused", redirectTo, resp.StatusCode)
	}
	var blocked *BlockedError
	if !errors.As(err, &blocked) || blocked.Class != Loopback {
		t.Errorf("redirect to %s: error = %v, want a loopback *BlockedError", redirectTo, err)
	}
	if n := asked.Load(); n != 1 {
		t.Errorf("the proxy was asked %d times, want once", n)
	}
	if n := hits.Load(); n != 0 {
		t.Errorf("loopback server got %d requests, want 0", n)
	}
}

func TestSharedTransportIsOnePerSetting(t *testing.T) {
	if SharedTransport(false) != SharedTransport(false) || SharedTransport(true) != SharedTransport(true) {
		t.Error("SharedTransport returned a new transport for the same setting")
	}
	if SharedTransport(false) == SharedTransport(true) {
		t.Error("SharedTransport returned one transport for both settings")
	}
}
