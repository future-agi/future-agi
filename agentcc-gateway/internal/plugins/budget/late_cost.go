package budget

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"time"

	budgetpkg "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// booking is where a call that waits for its cost counts, as its request ended, and
// what it holds in the shared ledger. A hold in one gateway's memory ends with the
// request.
type booking struct {
	OrgID  string       `json:"org_id,omitempty"`
	Levels []spendLevel `json:"levels,omitempty"`
	Holds  []sharedHold `json:"holds,omitempty"`
	Node   *nodeSpend   `json:"node,omitempty"`
}

type sharedHold struct {
	spendLevel
	ID string `json:"id"`
}

// nodeSpend is a call as the budgets of the config file count it.
type nodeSpend struct {
	Team    string            `json:"team,omitempty"`
	Users   []string          `json:"users,omitempty"`
	KeyName string            `json:"key_name,omitempty"`
	Model   string            `json:"model"`
	Routed  string            `json:"routed,omitempty"`
	Tags    map[string]string `json:"tags,omitempty"`
}

func nodeSpendOf(rc *models.RequestContext, id identity) nodeSpend {
	n := nodeSpend{Team: id.team, Users: id.users, KeyName: id.keyName, Model: rc.Model, Routed: rc.RoutedModel, Tags: id.tags}
	if rc.FallbackModel != "" {
		n.Model, n.Routed = rc.FallbackModel, ""
	}
	return n
}

func (n nodeSpend) record(t *budgetpkg.Tracker, cost float64) {
	t.RecordSpendUsersRouted(n.Team, n.Users, n.KeyName, n.Model, n.Routed, n.Tags, cost)
}

func (n nodeSpend) recordLate(t *budgetpkg.Tracker, id string, again bool, cost float64) bool {
	return t.RecordLateSpend(id, again, n.Team, n.Users, n.KeyName, n.Model, n.Routed, n.Tags, cost)
}

// Booking implements finalcost.Booker. A strict cap is not in it: it refuses every
// stream (QualifyCapChat), and only a stream waits for its cost.
func (p *Plugin) Booking(rc *models.RequestContext) (json.RawMessage, error) {
	var b booking
	if orgID := rc.Metadata[tenant.MetadataKeyOrgID]; orgID != "" && p.tenantStore != nil {
		var budgets *tenant.BudgetsConfig
		cfg, isProvider, _ := p.tenantStore.GetWithProviderIndex(orgID)
		if cfg != nil {
			budgets = cfg.Budgets
		}
		b.OrgID, b.Levels = orgID, spendLevels(budgets, isProvider, rc)
	}
	if p.enabled && p.tracker != nil {
		n := nodeSpendOf(rc, extractIdentity(rc))
		b.Node = &n
	}
	if v, ok := p.orgHolds.Load(rc); ok {
		res := v.(*orgBudgetReservation)
		res.mu.Lock()
		defer res.mu.Unlock()
		for _, h := range res.holds {
			if h.id != "" {
				b.Holds = append(b.Holds, sharedHold{spendLevel{h.counted, h.key, h.period, h.model}, h.id})
			}
		}
	}
	return json.Marshal(b)
}

// Keep implements finalcost.Booker.
func (p *Plugin) Keep(_ context.Context, raw json.RawMessage, ttl time.Duration) error {
	var b booking
	if err := json.Unmarshal(raw, &b); err != nil {
		return err
	}
	ledger, ok := p.redisBudget.(interface {
		ExtendHold(org, level, key, period, holdID string, ttl time.Duration) (held, ok bool)
	})
	if !ok {
		return nil
	}
	lost := 0
	for _, h := range b.Holds {
		if held, _ := ledger.ExtendHold(b.OrgID, h.Level, redisKeyPart(h.Key), h.Period, h.ID, ttl); !held {
			lost++
		}
	}
	if lost > 0 {
		return fmt.Errorf("%d of %d holds could not be extended", lost, len(b.Holds))
	}
	return nil
}

// Book implements finalcost.Booker. The cost counts in the period in which it is
// settled, as that of a call that runs into a new period does.
func (p *Plugin) Book(_ context.Context, id string, again bool, raw json.RawMessage, micros int64) error {
	var b booking
	if err := json.Unmarshal(raw, &b); err != nil {
		return err
	}
	counted := true
	if cost := float64(micros) / 1e6; cost > 0 {
		if b.Node != nil && p.tracker != nil {
			counted = b.Node.recordLate(p.tracker, id, again, cost)
		}
		counted = p.recordLateLevels(id, again, b.OrgID, b.Levels, cost) && counted
	}
	if ledger, ok := p.redisBudget.(budgetpkg.GlobalBudgetHoldBackend); ok {
		for _, h := range b.Holds {
			ledger.ReleaseHold(b.OrgID, h.Level, redisKeyPart(h.Key), h.Period, h.Model, h.ID)
		}
	}
	if again && !counted {
		return errors.New("Redis did not take all of it")
	}
	return nil
}

var _ budgetpkg.LateSpendBackend = (*redisstate.BudgetStore)(nil)

// recordLateLevels is recordLevels for the call id. When it is booked again, the counters
// in this gateway's memory do not get it: it may be in them, and a budget reads the larger
// of them and the shared one. It reports false when a shared one did not take it.
func (p *Plugin) recordLateLevels(id string, again bool, orgID string, levels []spendLevel, cost float64) bool {
	late, shared := p.redisBudget.(budgetpkg.LateSpendBackend)
	hc, now, all := p.getOrgHierarchy(orgID), p.clock(), true
	for _, l := range levels {
		if !again {
			p.recordToCounter(hc.getOrCreateCounter(l.Level, l.Key), l.Model, cost, l.Period, now)
		}
		if shared && !late.RecordLateSpend(id, orgID, l.Level, redisKeyPart(l.Key), l.Period, l.Model, cost) {
			all = false
		}
	}
	return all
}
