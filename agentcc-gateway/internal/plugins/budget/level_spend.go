package budget

// LevelSpend is what one budget level of an organization (level "key", key
// "ci") counted in its current period, as the budget check reads it. Money
// held for calls in flight is not spend and is not in it. known is false when
// the number could be too low: the spend of this period is not read yet after
// a start, also for an organization whose calls do not wait for it
// (budgets.fail_mode=open), or the shared ledger cannot be read.
func (p *Plugin) LevelSpend(orgID, level, key, period string) (usd float64, known bool) {
	if p.seedHeld(orgID, period) {
		return 0, false
	}
	bc := p.getOrgHierarchy(orgID).getOrCreateCounter(level, key)
	usd, _, known = p.getCounterSpendLedger(bc, orgID, level, key, period, p.clock())
	if !known {
		return 0, false
	}
	return usd, true
}
