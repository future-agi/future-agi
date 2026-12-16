package mcp

import (
	"encoding/json"

	"github.com/futureagi/agentcc-gateway/internal/mcp/credtemplate"
)

// VerifyArgumentsCatalog is a catalog that also names, for a REST provider,
// the fixed arguments its verify tool is called with
// (auth.verify.arguments), such as Shopify's read-only { shop { name } }
// query. A catalog without it calls every verify tool with no arguments.
type VerifyArgumentsCatalog interface {
	VerifyArguments(app, provider string) json.RawMessage
}

// probeVerifyArguments are the verify tool's fixed arguments for the provider
// req.CatalogRef names, or nil when there are none.
func (s *Server) probeVerifyArguments(req ProbeRequest) json.RawMessage {
	if req.CatalogRef == "" {
		return nil
	}
	ref, err := credtemplate.ParseRef(req.CatalogRef)
	if err != nil {
		return nil
	}
	p := s.probeCatalog.Load()
	if p == nil {
		return nil
	}
	if v, ok := (*p).(VerifyArgumentsCatalog); ok {
		return v.VerifyArguments(ref.App, ref.Provider)
	}
	return nil
}

// verifyArguments are the arguments a verify tool is called with: the
// catalog's fixed ones (an empty object for none), and whether they give
// every argument the listed tool requires. Arguments that are not a JSON
// object never fit, so the tool is not run.
func verifyArguments(fixed json.RawMessage, required []string) (map[string]any, bool) {
	args := map[string]any{}
	if fixed != nil {
		var given map[string]any
		if json.Unmarshal(fixed, &given) != nil || given == nil {
			return nil, false
		}
		args = given
	}
	for _, name := range required {
		if _, ok := args[name]; !ok {
			return nil, false
		}
	}
	return args, true
}
