package egress

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"
)

// scopedDialer is a guard whose RuntimeGuard has the given runtime ("" none:
// the ordinary client), with allow as its private_allow list.
type scopedDialer struct {
	*Dialer
	rg *RuntimeGuard
}

func runtimeDialer(t *testing.T, runtime string, allow ...string) scopedDialer {
	t.Helper()
	d := mustNew(t, allow...)
	if runtime == "" {
		return scopedDialer{Dialer: d}
	}
	rg, err := NewRuntimeGuard(d, runtime)
	if err != nil {
		t.Fatalf("NewRuntimeGuard: %v", err)
	}
	return scopedDialer{Dialer: d, rg: rg}
}

func (s scopedDialer) RuntimeClient(timeout time.Duration, endpoint string) *http.Client {
	if s.rg == nil {
		return s.Dialer.HTTPClient(timeout)
	}
	return s.rg.Client(timeout, endpoint)
}

func wantRefused(t *testing.T, err error) {
	t.Helper()
	var refused *RefusedError
	if !errors.As(err, &refused) {
		t.Fatalf("error = %v, want a *RefusedError", err)
	}
}

// A call to exactly the endpoint the caller was built for reaches the runtime.
func TestRuntimeClientReachesItsOwnEndpoint(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))
	resp, err := d.RuntimeClient(5*time.Second, rt.URL+"/gmail/mcp").Get(rt.URL + "/gmail/mcp")
	if err != nil {
		t.Fatalf("Get: %v", err)
	}
	resp.Body.Close()
	if hits.Load() != 1 {
		t.Fatalf("hits = %d, want 1", hits.Load())
	}
}

// The same host:port is refused for every other client: private egress is
// not opened for an org-supplied URL.
func TestRuntimeAddressRefusedForOrdinaryClient(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))
	_, err := d.HTTPClient(5 * time.Second).Get(rt.URL + "/gmail/mcp")
	wantRefused(t, err)
	if hits.Load() != 0 {
		t.Fatalf("the runtime was reached %d times", hits.Load())
	}
}

// Another app's path, a traversal, a query and another scheme-equal path are
// refused before any connection.
func TestRuntimeClientRefusesOtherPaths(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))
	c := d.RuntimeClient(5*time.Second, rt.URL+"/gmail/mcp")
	for _, path := range []string{"/slack/mcp", "/gmail/mcp/../slack/mcp", "/gmail/mcp/", "/gmail/mcp?x=1", "/", "/gmail/%6Dcp", "/gmail/mcp%2f..%2fslack"} {
		t.Run(path, func(t *testing.T) {
			_, err := c.Get(rt.URL + path)
			wantRefused(t, err)
		})
	}
	if hits.Load() != 0 {
		t.Fatalf("the runtime was reached %d times", hits.Load())
	}
}

// A redirect from the runtime's endpoint to another path on it is refused,
// and so is a redirect into the runtime from anywhere else.
func TestRuntimeClientRedirects(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))

	hop := redirector(t, rt.URL+"/slack/mcp")
	// The hop is public-looking to no one: it is loopback and unlisted.
	_, err := d.HTTPClient(5 * time.Second).Get(hop.URL)
	wantRefused(t, err)

	// A redirect into the runtime: an ordinary client's dial is refused.
	into := redirector(t, rt.URL+"/gmail/mcp")
	d2 := runtimeDialer(t, hostPort(t, rt), hostPort(t, into))
	_, err = d2.HTTPClient(5 * time.Second).Get(into.URL)
	wantRefused(t, err)

	if hits.Load() != 0 {
		t.Fatalf("the runtime was reached %d times", hits.Load())
	}
}

func TestRuntimeClientRedirectWithinRuntimeToOtherPath(t *testing.T) {
	var hits atomic.Int32
	mux := http.NewServeMux()
	mux.HandleFunc("/gmail/mcp", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/slack/mcp", http.StatusFound)
	})
	mux.HandleFunc("/slack/mcp", func(w http.ResponseWriter, r *http.Request) { hits.Add(1) })
	rt := newTestServer(t, mux)
	d := runtimeDialer(t, hostPort(t, rt))
	_, err := d.RuntimeClient(5*time.Second, rt.URL+"/gmail/mcp").Get(rt.URL + "/gmail/mcp")
	wantRefused(t, err)
	if hits.Load() != 0 {
		t.Fatalf("the other app's path was reached %d times", hits.Load())
	}
}

// With no runtime configured the scoped client refuses as private egress does.
func TestRuntimeClientUnsetIsRefused(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, "")
	_, err := d.RuntimeClient(5*time.Second, rt.URL+"/gmail/mcp").Get(rt.URL + "/gmail/mcp")
	wantRefused(t, err)
	if hits.Load() != 0 {
		t.Fatalf("hits = %d", hits.Load())
	}
}

// An endpoint on any other host than the configured runtime gets no allowance.
func TestRuntimeClientOtherHostIsRefused(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	other := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))
	_, err := d.RuntimeClient(5*time.Second, other.URL+"/gmail/mcp").Get(other.URL + "/gmail/mcp")
	wantRefused(t, err)
	if hits.Load() != 0 {
		t.Fatalf("hits = %d", hits.Load())
	}
}

// Metadata hosts are refused for the key as for private_allow.
func TestConnectorsRuntimeRefusesMetadata(t *testing.T) {
	for _, addr := range []string{"169.254.169.254:80", "metadata.google.internal:80", "10.0.0.0/8", "http://runtime:8790", "runtime", "runtime:0", "runtime:8790/x"} {
		if _, err := NewRuntimeGuard(mustNew(t), addr); err == nil {
			t.Errorf("NewRuntimeGuard accepted connectors runtime %q", addr)
		}
	}
	if _, err := NewRuntimeGuard(mustNew(t), "agentcc-connectors:8790"); err != nil {
		t.Errorf("NewRuntimeGuard refused a host:port: %v", err)
	}
}

func newTestServer(t *testing.T, h http.Handler) *httptest.Server {
	t.Helper()
	s := httptest.NewServer(h)
	t.Cleanup(s.Close)
	return s
}
