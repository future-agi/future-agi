package main

import (
	"fmt"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream"
	"github.com/futureagi/agentcc-gateway/internal/mcp/vendors"
)

// initMCPUpstream is the MCP wiring step "upstream" (mcpWiringOrder). It
// installs the upstream client factory as deps.ClientFactory. The
// factory reads its dialer from the server's deps when it builds a client,
// never here: the SSRF guard is set by the later "probe" step, and the
// pools build only after SetDeps. The static YAML clients get their call
// settings (timeout_ms, forward_headers, mcp.max_result_bytes) and era when
// they are built (mcp.StaticPoolClientConfig), so nothing is applied
// after connect.
func initMCPUpstream(d *wiringDeps, deps *mcp.Deps) error {
	var maxResult int64
	if d.cfg != nil {
		maxResult = d.cfg.MCP.MaxResultBytes
	}
	factory := upstream.NewFactory(upstream.Options{MaxResultBytes: maxResult})
	deps.ClientFactory = factory.Build
	// The add-time probe asks the factory's own runtime decision, so a
	// server is checked when added exactly as its calls will dial.
	deps.RuntimeClientFor = factory.RuntimeClientFor
	d.afterServer(func() error {
		if d.server == nil {
			return nil
		}
		srv := d.server.MCP()
		if srv == nil {
			return nil
		}
		factory.SetDialerSource(func() mcp.Dialer { return srv.Deps().Dialer })
		// mcp.egress.connectors_runtime: off unless set. It opens one
		// plain-http endpoint per catalog-declared server, never an address.
		if d.cfg == nil || d.cfg.MCP.Egress.ConnectorsRuntime == "" {
			return nil
		}
		// Read the shared wiring deps: every MCP init has run by now, but the
		// callback that hands them to the server (runMCPWiring's SetDeps) is
		// registered after this one, so the server still holds its defaults.
		guard, ok := deps.Dialer.(*egress.Dialer)
		admission, _ := deps.ClientAdmission.(*vendors.ClientAdmission)
		if !ok || admission == nil {
			return fmt.Errorf("mcp.egress.connectors_runtime is set without the egress guard and the connector catalog")
		}
		rg, err := egress.NewRuntimeGuard(guard, d.cfg.MCP.Egress.ConnectorsRuntime)
		if err != nil {
			return err
		}
		admission = admission.WithConnectorsRuntime(rg.Addr())
		deps.ClientAdmission = admission
		factory.SetRuntime(rg.Addr(), rg.Client, admission.RuntimeEndpoint)
		return nil
	})
	return nil
}
