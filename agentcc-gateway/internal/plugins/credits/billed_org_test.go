package credits

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// A managed request whose key is bound to no org is refused before any hold
// and any provider call; billing never falls back to a header or default org.
func TestManagedRequestWithoutBoundOrgRefused(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	rc := managedRequest("req-noorg", 100)
	defer rc.Release()
	delete(rc.Metadata, "org_id")
	delete(rc.Metadata, "key_org_id")
	rc.Metadata["x_org_id"] = testOrg // a header-derived value is never an org
	res := g.plugin.ProcessRequest(context.Background(), rc)
	if res.Error == nil {
		t.Fatal("a managed request with no bound org was admitted")
	}
	if res.Error.Status != http.StatusForbidden || res.Error.Code != "managed_org_required" {
		t.Fatalf("status %d code %s, want 403 managed_org_required", res.Error.Status, res.Error.Code)
	}
	if a := g.account(t); a.HeldMicros != 0 || a.SpentMicros != 0 {
		t.Fatalf("account = %+v, want nothing held", a)
	}
	if out := g.mem.Outbox(testOrg); len(out) != 0 {
		t.Fatalf("outbox = %v", out)
	}
}

// Platform-funded keys are not billed to an org and are unaffected.
func TestPlatformFundedRequestWithoutOrgStillAdmitted(t *testing.T) {
	g := newManagedGateway(t, 1_000_000)
	rc := managedRequest("req-pf", 100)
	defer rc.Release()
	delete(rc.Metadata, "org_id")
	rc.Metadata[models.MetadataKeyBilling] = models.BillingPlatformFunded
	if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("platform-funded refused: %v", res.Error)
	}
}

type orgLedgerRig struct {
	name   string
	ledger *OrgLedger
	outbox func(t *testing.T, org string) []map[string]string
}

func orgLedgerRigs(t *testing.T) []orgLedgerRig {
	mem := billing.NewMemoryLedger()
	rigs := []orgLedgerRig{{name: "memory", ledger: NewOrgLedger(mem),
		outbox: func(_ *testing.T, org string) []map[string]string { return mem.Outbox(org) }}}
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Log("TEST_REDIS_ADDR unset: the redisstate store is not exercised")
		return rigs
	}
	db := 3
	if v := os.Getenv("TEST_REDIS_DB"); v != "" {
		db, _ = strconv.Atoi(v)
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatalf("TEST_REDIS_ADDR=%s set but unreachable: %v", addr, err)
	}
	prefix := fmt.Sprintf("test:billed-org:%s:%d:", t.Name(), time.Now().UnixNano())
	rdb := client.Redis()
	t.Cleanup(func() {
		ctx := context.Background()
		iter := rdb.Scan(ctx, 0, prefix+"*", 1000).Iterator()
		var keys []string
		for iter.Next(ctx) {
			keys = append(keys, iter.Val())
		}
		if len(keys) > 0 {
			rdb.Del(ctx, keys...)
		}
		client.Close()
	})
	store := redisstate.NewManagedCreditStore(client, prefix)
	return append(rigs, orgLedgerRig{name: "redisstate", ledger: NewOrgLedger(store),
		outbox: func(t *testing.T, org string) []map[string]string {
			msgs, err := rdb.XRange(context.Background(), prefix+"mc:{"+org+"}:outbox", "-", "+").Result()
			if err != nil {
				t.Fatalf("read outbox: %v", err)
			}
			var out []map[string]string
			for _, m := range msgs {
				rec := map[string]string{}
				for k, v := range m.Values {
					rec[k] = fmt.Sprint(v)
				}
				out = append(out, rec)
			}
			return out
		}})
}

// Every hold and settlement record of a key-authenticated managed request
// names the key's bound org, on both ledgers; another org's account is untouched.
func TestSettlementRecordOrgIsTheKeysBoundOrg(t *testing.T) {
	const other = "org-other"
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			rig.ledger.SetMicros(testOrg, 1_000_000)
			rig.ledger.SetMicros(other, 1_000_000)
			p := New(true, nil)
			p.SetOrgLedger(rig.ledger, true)
			p.SetPrices(func(string, string, string) (models.PriceCard, bool) { return sonnet, true })

			rc := managedRequest("req-bound", 100)
			delete(rc.Metadata, "org_id")
			rc.Metadata["key_org_id"] = testOrg // the key's bound org, as the key store records it
			if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			acct, err := rig.ledger.Account(context.Background(), testOrg)
			if err != nil || acct.HeldMicros <= 0 {
				t.Fatalf("hold not on the bound org: %+v %v", acct, err)
			}
			if o, _ := rig.ledger.Account(context.Background(), other); o.HeldMicros != 0 {
				t.Fatalf("another org was held: %+v", o)
			}
			rc.Billing.BilledMicros, rc.Billing.UpstreamMicros = 5_670, 5_400
			rc.Billing.CostSource = models.CostSourceProviderReported
			rc.AddAttempt(models.Attempt{Kind: models.AttemptPrimary, Provider: "openrouter", Model: "anthropic/claude-sonnet-5.5",
				CredentialType: models.CredentialManaged, Outcome: models.OutcomeSuccess, UpstreamCostMicros: 5_400, BilledCostMicros: 5_670})
			p.ProcessResponse(context.Background(), rc)
			rc.Release()

			out := rig.outbox(t, testOrg)
			if len(out) != 1 || out[0]["org_id"] != testOrg || out[0]["kind"] != "spend" {
				t.Fatalf("outbox of the bound org = %v, want one spend with org_id %s", out, testOrg)
			}
			if o := rig.outbox(t, other); len(o) != 0 {
				t.Fatalf("another org's outbox = %v", o)
			}
		})
	}
}

// A call that cost more than its hold is charged in full, also below zero.
func TestCostAboveTheHoldIsChargedInFull(t *testing.T) {
	for _, rig := range orgLedgerRigs(t) {
		t.Run(rig.name, func(t *testing.T) {
			g := newManagedGateway(t, 0)
			rig.ledger.SetMicros(testOrg, 20_000)
			g.plugin.SetOrgLedger(rig.ledger, true)
			rc := managedRequest("req-above", 1_000)
			defer rc.Release()
			if res := g.plugin.ProcessRequest(context.Background(), rc); res.Error != nil {
				t.Fatal(res.Error)
			}
			rc.Billing.BilledMicros = 50_000
			g.plugin.ProcessResponse(context.Background(), rc)
			a, err := rig.ledger.Account(context.Background(), testOrg)
			if err != nil || a.SpentMicros != 50_000 || a.HeldMicros != 0 || a.AvailableMicros() != -30_000 {
				t.Errorf("account %+v, %v; want 50,000 spent of 20,000", a, err)
			}
		})
	}
}
