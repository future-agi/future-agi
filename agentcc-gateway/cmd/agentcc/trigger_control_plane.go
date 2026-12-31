package main

import (
	"fmt"
	"log/slog"
	"strings"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/connectortriggers"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/server"
)

var _ server.ConnectorTriggerControlPlane = (*connectortriggers.ControlPlane)(nil)

func connectorTriggerDeliveryBaseURL(cfg *config.Config) string {
	if cfg == nil {
		return ""
	}
	for _, candidate := range []string{cfg.ControlPlane.URL, cfg.MCP.Django.BaseURL} {
		trimmed := strings.TrimRight(strings.TrimSpace(candidate), "/")
		if trimmed != "" && connectortriggers.ValidateDeliveryBaseURL(trimmed) == nil {
			return trimmed
		}
	}
	return ""
}

// configureConnectorTriggerControlPlane wires the production
// ConnectorTriggerControlPlane onto d.triggerControlPlane when MCP or
// connector triggers are enabled and persistent Redis + state keys + tenant
// config are available. When disabled or unconfigured, it leaves
// d.triggerControlPlane nil so non-trigger deployments fail closed cleanly.
func configureConnectorTriggerControlPlane(d *wiringDeps) error {
	if d == nil || d.cfg == nil || d.triggerControlPlane != nil {
		return nil
	}
	if !d.cfg.MCP.Enabled && !d.cfg.ConnectorTriggersConfigured() {
		return nil
	}
	if len(d.cfg.MCP.StateKeys) == 0 || d.redis == nil || d.tenantStore == nil {
		return nil
	}
	for i, key := range d.cfg.MCP.StateKeys {
		if len(key) < config.MinMCPStateKeyBytes {
			return fmt.Errorf("connector trigger control plane state key %d is %d bytes; minimum is %d", i, len(key), config.MinMCPStateKeyBytes)
		}
	}

	manifestCat := d.connectorManifest
	if manifestCat == nil {
		loaded, err := connectors.Load(d.cfg.Connectors.CatalogDir)
		if err != nil {
			return err
		}
		manifestCat = loaded.Records
		d.connectorManifest = manifestCat
	}

	deliveryBaseURL := connectorTriggerDeliveryBaseURL(d.cfg)
	deliverySigningSecret := ""
	if candidate := strings.TrimSpace(d.cfg.MCP.Django.InternalTokenSecret); len(candidate) >= config.MinMCPStateKeyBytes {
		deliverySigningSecret = candidate
	}
	index := redisstate.NewConnectorTriggerStore(d.redis, redisKeyPrefix(d.cfg))
	codec, err := mcp.NewStateCodec(d.cfg.MCP.StateKeys, false)
	if err != nil {
		return err
	}
	var tenantsLoaded func() (bool, bool) // Without a control plane there is no load to wait for.
	if d.cfg.ControlPlane.URL != "" {
		tenantsLoaded = func() (bool, bool) {
			return d.tenantStore.OrgConfigsLoaded(), d.tenantStore.InitialSyncComplete()
		}
	}
	cp, err := connectortriggers.NewControlPlane(connectortriggers.ControlPlaneOptions{
		Tenants:               d.tenantStore,
		TenantsLoaded:         tenantsLoaded,
		Catalog:               manifestCat,
		Index:                 index,
		Secrets:               index,
		SecretCodec:           codec,
		PublicBaseURL:         d.cfg.Server.ConnectorTriggerPublicURL,
		StateKeys:             d.cfg.MCP.StateKeys,
		DeliveryBaseURL:       deliveryBaseURL,
		DeliverySigningSecret: deliverySigningSecret,
		AdminTokens: func() []string {
			if d.cfg == nil {
				return nil
			}
			if d.cfg.Admin.Token == "" {
				return []string{d.cfg.ControlPlane.AdminToken}
			}
			return []string{d.cfg.Admin.Token, d.cfg.Admin.PreviousToken, d.cfg.ControlPlane.AdminToken}
		},
		TriggerAdminTokenDigests: func() []string {
			if d.cfg == nil {
				return nil
			}
			return []string{d.cfg.Admin.TriggerAdminTokenSHA256, d.cfg.Admin.TriggerAdminTokenSHA256Next}
		},
	})
	if err != nil {
		return err
	}
	d.triggerControlPlane = cp
	slog.Info("connector trigger control plane initialized", "delivery_configured", deliveryBaseURL != "")
	return nil
}
