package main

import (
	"context"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

// pollEnabledTriggerControlPlane combines an existing ConnectorTriggerControlPlane
// with the production PollControlPlane client so wiring starts the Gmail poller
// whenever the Django internal channel is configured.
type pollEnabledTriggerControlPlane struct {
	server.ConnectorTriggerControlPlane
	connectortriggers.PollControlPlane
}

var (
	_ server.ConnectorTriggerControlPlane = (*pollEnabledTriggerControlPlane)(nil)
	_ connectortriggers.PollControlPlane  = (*pollEnabledTriggerControlPlane)(nil)
)

func initConnectorTriggers(d *wiringDeps) error {
	// Missing persistent keys remain unavailable; never use ephemeral MCP dev
	// state for accepted jobs which must survive process/replica replacement.
	var codec connectortriggers.StateCodec
	if d.cfg != nil && len(d.cfg.MCP.StateKeys) != 0 {
		persistent, err := mcp.NewStateCodec(d.cfg.MCP.StateKeys, false)
		if err != nil {
			return err
		}
		codec = persistent
	}

	var defaultPollCP connectortriggers.PollControlPlane
	if d.cfg != nil && codec != nil &&
		strings.TrimSpace(d.cfg.MCP.Django.BaseURL) != "" &&
		strings.TrimSpace(d.cfg.MCP.Django.InternalTokenSecret) != "" {
		cp, err := connectortriggers.NewHTTPPollControlPlane(connectortriggers.HTTPPollControlPlaneOptions{
			BaseURL:     d.cfg.MCP.Django.BaseURL,
			Secret:      d.cfg.MCP.Django.InternalTokenSecret,
			AdminTokens: []string{d.cfg.Admin.Token, d.cfg.ControlPlane.AdminToken},
		})
		if err != nil {
			return err
		}
		defaultPollCP = cp
	}

	d.afterServer(func() error {
		if d.triggerControlPlane != nil && defaultPollCP != nil {
			if _, ok := d.triggerControlPlane.(connectortriggers.PollControlPlane); !ok {
				d.triggerControlPlane = &pollEnabledTriggerControlPlane{
					ConnectorTriggerControlPlane: d.triggerControlPlane,
					PollControlPlane:             defaultPollCP,
				}
			}
		}

		service := &connectortriggers.Service{Store: redisstate.NewConnectorTriggerStore(d.redis, redisKeyPrefix(d.cfg)), Codec: codec, Resolver: d.triggerControlPlane}
		d.server.SetConnectorTriggers(service, d.triggerControlPlane)
		if codec != nil && d.redis != nil {
			var pollCP connectortriggers.PollControlPlane
			if d.triggerControlPlane != nil {
				ctx := d.ctx
				if ctx == nil {
					return context.Canceled
				}
				worker := &connectortriggers.Worker{Service: service, Keys: d.triggerControlPlane, Sender: connectortriggers.NewSender()}
				go worker.Run(ctx, d.triggerControlPlane.Organizations)
				if p, ok := d.triggerControlPlane.(connectortriggers.PollControlPlane); ok {
					pollCP = p
				}
			} else if defaultPollCP != nil {
				pollCP = defaultPollCP
			}
			if pollCP != nil {
				ctx := d.ctx
				if ctx == nil {
					return context.Canceled
				}
				gmailPoller := connectortriggers.NewGmailPollAdapter(pollCP)
				poller := &connectortriggers.Poller{
					Service: service,
					Targets: pollCP,
					Adapters: map[string]connectortriggers.PollAdapter{
						"gmail/new_email": gmailPoller,
						"gmail":           gmailPoller,
					},
				}
				go poller.Run(ctx)
			}
		}
		return nil
	})
	return nil
}
