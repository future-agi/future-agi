package main

import (
	"encoding/json"
	"log/slog"
	"runtime/debug"
	"sync"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate/catalogparts"
)

type probeVerifyTooler interface {
	VerifyTool(app, provider string) string
}

type probeVerifyArguer interface {
	VerifyArguments(app, provider string) json.RawMessage
}

// lazyEmbeddedCatalog defers decoding the embedded connector catalog until the
// first caller queries a provider's credential parts or verify metadata. When
// MCP and connector triggers are disabled, this avoids paying the startup CPU
// and heap cost of decoding the full embedded bundle while keeping identical
// validation behavior if a pushed config later references a catalog provider.
type lazyEmbeddedCatalog struct {
	once    sync.Once
	catalog credtemplate.Catalog
}

func (l *lazyEmbeddedCatalog) load() credtemplate.Catalog {
	l.once.Do(func() {
		cat, err := connectors.Load("")
		if err != nil {
			slog.Error("lazy connector catalog load failed", "error", err)
			return
		}
		l.catalog = catalogparts.FromManifest(cat.Records)
		slog.Info("connector catalog loaded lazily", "source", cat.Source, "apps", len(cat.Records.Apps))
	})
	return l.catalog
}

func (l *lazyEmbeddedCatalog) CredentialParts(app, provider string) (string, []credtemplate.Declared, bool) {
	cat := l.load()
	if cat == nil {
		return "", nil, false
	}
	return cat.CredentialParts(app, provider)
}

func (l *lazyEmbeddedCatalog) VerifyTool(app, provider string) string {
	cat := l.load()
	if v, ok := cat.(probeVerifyTooler); ok {
		return v.VerifyTool(app, provider)
	}
	return ""
}

func (l *lazyEmbeddedCatalog) VerifyArguments(app, provider string) json.RawMessage {
	cat := l.load()
	if v, ok := cat.(probeVerifyArguer); ok {
		return v.VerifyArguments(app, provider)
	}
	return nil
}

func needsEagerConnectorCatalog(d *wiringDeps) bool {
	if d.cfg == nil {
		return false
	}
	return d.cfg.Connectors.CatalogDir != "" || d.cfg.MCP.Enabled || d.cfg.ConnectorTriggersConfigured()
}

// initConnectors wires the connector catalog: an explicit connectors.catalog_dir
// or an enabled MCP / connector-triggers gateway loads eagerly at startup so
// invalid operator directories fail fast. When neither is enabled, the embedded
// catalog is wrapped in a sync.Once lazy loader so startup avoids decoding the
// full bundle unless a pushed config or probe actually accesses it.
func initConnectors(d *wiringDeps) error {
	if needsEagerConnectorCatalog(d) {
		dir := d.cfg.Connectors.CatalogDir
		cat, err := connectors.Load(dir)
		if err != nil {
			return err
		}
		d.connectorCatalog = catalogparts.FromManifest(cat.Records)
		d.connectorManifest = cat.Records
		// Reading a catalog takes several times the memory of the records it
		// leaves. Give that back now, before the gateway serves its first call.
		debug.FreeOSMemory()
		slog.Info("connector catalog loaded", "source", cat.Source, "apps", len(cat.Records.Apps))
	} else {
		d.connectorCatalog = &lazyEmbeddedCatalog{}
		slog.Info("connector catalog deferred until first access")
	}
	d.afterServer(func() error {
		if d.server != nil {
			if h := d.server.OrgConfigHandlers(); h != nil {
				h.SetConnectorCatalog(d.connectorCatalog)
			}
			// The add-time probe reads the same catalog for the fixed header
			// constants of a provider it lists.
			if m := d.server.MCP(); m != nil {
				m.SetProbeCatalog(d.connectorCatalog)
			}
		}
		return nil
	})
	return nil
}
