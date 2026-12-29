package capability

import (
	"context"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// ManagedAvailable is whether a call of capability for req could be served by
// vendor's managed key right now, for the caller: the switches admit it, the
// operator holds a key, and the org's credit covers its worst-case hold.
// /v1/capabilities reports it per vendor.
func (c *Core) ManagedAvailable(rc *models.RequestContext, capability, vendor string, req Request) bool {
	req.Providers = []string{vendor}
	cands, _, err := c.selectCandidates(rc, capability, req)
	if err != nil {
		return false
	}
	for _, cand := range cands {
		if !cand.managed() || cand.vendor != vendor {
			continue
		}
		if c.opts.Ledger == nil || c.refuseSettlementOff(capability) != nil || c.refuseEndpoint(capability, cand) != nil {
			return false
		}
		acct, err := c.opts.Ledger.Account(context.Background(), orgOf(rc))
		if err != nil {
			return false
		}
		return acct.AvailableMicros() >= c.worstCase(cand, req)
	}
	return false
}
