package server

import "slices"

// providersListing are the providers that list model under this very name, or
// that a model map gives it to: the organization's own and the gateway's.
func (h *Handlers) providersListing(orgID, model string) []string {
	var ids []string
	if h.registry != nil {
		ids = h.registry.ProvidersFor(model)
	}
	if h.tenantStore == nil {
		return ids
	}
	if orgCfg := h.tenantStore.Get(orgID); orgCfg != nil {
		for id, pcfg := range orgCfg.Providers {
			if orgProviderUsable(pcfg) && (orgCfg.ModelMap[model] == id || slices.Contains(pcfg.Models, model)) {
				ids = append(ids, id)
			}
		}
	}
	return ids
}
