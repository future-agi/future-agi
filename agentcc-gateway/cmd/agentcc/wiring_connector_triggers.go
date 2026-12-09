package main

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func initConnectorTriggers(d *wiringDeps) error {
	// Missing persistent keys remain unavailable; never use ephemeral MCP dev
	// state for accepted jobs which must survive process/replica replacement.
	var codec connectortriggers.StateCodec
	if len(d.cfg.MCP.StateKeys) != 0 {
		persistent, err := mcp.NewStateCodec(d.cfg.MCP.StateKeys, false)
		if err != nil {
			return err
		}
		codec = persistent
	}
	d.afterServer(func() error {
		service := &connectortriggers.Service{Store: redisstate.NewConnectorTriggerStore(d.redis, redisKeyPrefix(d.cfg)), Codec: codec, Resolver: d.triggerControlPlane}
		d.server.SetConnectorTriggers(service, d.triggerControlPlane)
		if d.triggerControlPlane != nil && codec != nil && d.redis != nil {
			ctx := d.ctx
			if ctx == nil {
				return context.Canceled
			}
			worker := &connectortriggers.Worker{Service: service, Keys: d.triggerControlPlane, Sender: connectortriggers.NewSender()}
			go worker.Run(ctx, d.triggerControlPlane.Organizations)
		}
		return nil
	})
	return nil
}
