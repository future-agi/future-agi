package upstream

import (
	"context"
	"fmt"
	"net/http"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// ConnectTimeout bounds one client's connect (era detection, handshake and
// the first listing), as the static pool's connect has always been bounded.
const ConnectTimeout = 30 * time.Second

// Factory builds connected upstream clients: it is mcp.Deps.ClientFactory
// (Build). The dialer is read when a client is built, from the server's deps
// once the wiring has handed them over (SetDialerSource), so the SSRF guard
// the later probe wiring step installs is the one every client dials through.
type Factory struct {
	dialer         atomic.Pointer[func() mcp.Dialer]
	maxResultBytes int64
	runtime        atomic.Pointer[runtimeScope]
}

// runtimeScope is the connectors-runtime allowance: the runtime's address, the
// client that may dial it for one endpoint, and the catalog's verdict on a
// server (catalog_ref, URL) pair.
type runtimeScope struct {
	addr     string
	client   func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client
	declared func(catalogRef, url, addr string) bool
}

// SetRuntime lets a client whose catalog_ref and URL declared says are the
// catalog's connectors-runtime call dial addr for that URL alone. Never set:
// no server dials the runtime.
func (f *Factory) SetRuntime(addr string, client func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client, declared func(catalogRef, url, addr string) bool) {
	f.runtime.Store(&runtimeScope{addr: addr, client: client, declared: declared})
}

// RuntimeClientFor is the one connectors-runtime decision, shared by a
// server's calls (Build) and the add-time probe (mcp.Deps.RuntimeClientFor):
// the runtime's client maker when the runtime is set and the catalog says
// catalogRef at url is its own call for that runtime, else nil, and the server
// dials through the ordinary guard. It reads the runtime when called, so it is
// safe to hand out before SetRuntime and never opens anything when
// mcp.egress.connectors_runtime is unset.
func (f *Factory) RuntimeClientFor(catalogRef, url string) func(timeout time.Duration, endpoint string, sensitive ...string) *http.Client {
	rs := f.runtime.Load()
	if rs == nil || catalogRef == "" || !rs.declared(catalogRef, url, rs.addr) {
		return nil
	}
	return rs.client
}

// Options configure a Factory.
type Options struct {
	// MaxResultBytes is mcp.max_result_bytes, for a ClientConfig that does
	// not set its own.
	MaxResultBytes int64
}

// NewFactory returns a factory whose clients dial with a plain net.Dialer
// until SetDialerSource names the deps to read.
func NewFactory(o Options) *Factory {
	return &Factory{maxResultBytes: o.MaxResultBytes}
}

// SetDialerSource makes every later Build dial through source(), read when
// that client is built.
func (f *Factory) SetDialerSource(source func() mcp.Dialer) {
	f.dialer.Store(&source)
}

// Build connects one upstream client for cfg and returns it as an
// mcp.UpstreamClient. It is an mcp.ClientFactory.
func (f *Factory) Build(cfg mcp.ClientConfig) (mcp.UpstreamClient, error) {
	if cfg.Dialer == nil {
		if src := f.dialer.Load(); src != nil {
			cfg.Dialer = (*src)()
		}
	}
	if runtime := f.RuntimeClientFor(cfg.CatalogRef, cfg.URL); runtime != nil {
		cfg.RuntimeClient = runtime
	}
	if cfg.Call.MaxResultBytes <= 0 {
		cfg.Call.MaxResultBytes = f.maxResultBytes
	}
	c := mcp.NewClient(cfg)
	ctx, cancel := context.WithTimeout(context.Background(), ConnectTimeout)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		_ = c.Close()
		return nil, fmt.Errorf("connect mcp server %q: %w", cfg.ServerID, err)
	}
	return &client{c: c}, nil
}

var _ mcp.ClientFactory = (*Factory)(nil).Build
