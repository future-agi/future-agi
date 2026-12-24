package auth

import (
	"context"
	"testing"

	"github.com/google/uuid"
)

func TestValidateKeyRequiresActiveOrgMembershipForPersonalKey(t *testing.T) {
	ctx := context.Background()
	f := routingFixture{t: t, pool: routingDatabase(t)}

	orgA := uuid.NewString()
	orgB := uuid.NewString()
	wsA := f.workspace(orgA, true, true, false)
	wsB := f.workspace(orgB, true, true, false)
	userID := uuid.NewString()

	// orgA's founding user, created first, is the user orgA's system key acts
	// as; the member whose keys this test revokes is a later user of orgA.
	founderID := uuid.NewString()
	f.exec(`INSERT INTO accounts_user (id, email, name, is_active, organization_id, created_at) VALUES ($1, 'founder@example.com', 'Founder', true, $2, now() - interval '1 hour')`, founderID, orgA)
	f.exec(`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Owner', true, false, now())`, uuid.NewString(), founderID, orgA)

	f.exec(`INSERT INTO accounts_user (id, email, name, is_active, organization_id, created_at) VALUES ($1, 'member@example.com', 'Member', true, $2, now())`, userID, orgA)
	f.exec(`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Member', true, false, now())`, uuid.NewString(), userID, orgA)
	f.exec(`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Member', true, false, now())`, uuid.NewString(), userID, orgB)
	f.grant(userID, wsA, ptrInt(3), "workspace_member")
	f.grant(userID, wsB, ptrInt(3), "workspace_member")

	apiA, secretA := "personal-a-"+uuid.NewString(), "secret-a-"+uuid.NewString()
	apiB, secretB := "personal-b-"+uuid.NewString(), "secret-b-"+uuid.NewString()
	f.exec(`INSERT INTO accounts_orgapikey VALUES ($1, 'personal-a', $2, $3, $4, 'user', true, $5, $6, now(), now(), false, NULL, NULL, NULL)`,
		uuid.NewString(), apiA, secretA, orgA, userID, wsA)
	f.exec(`INSERT INTO accounts_orgapikey VALUES ($1, 'personal-b', $2, $3, $4, 'user', true, $5, $6, now(), now(), false, NULL, NULL, NULL)`,
		uuid.NewString(), apiB, secretB, orgB, userID, wsB)

	sysAPI, sysSecret := "sys-"+uuid.NewString(), "sys-secret-"+uuid.NewString()
	f.exec(`INSERT INTO accounts_orgapikey VALUES ($1, 'system', $2, $3, $4, 'system', true, NULL, $5, now(), now(), false, NULL, NULL, NULL)`,
		uuid.NewString(), sysAPI, sysSecret, orgA, wsA)

	for _, state := range []columnState{columnsMissing, columnsPresent} {
		r := routingResolver(f.pool, state)
		if res, err := r.ValidateKey(ctx, apiA, secretA); err != nil || res == nil || res.OrgID != orgA {
			t.Fatalf("state=%v active member orgA: got res=%v err=%v", state, res, err)
		}
		if res, err := r.ValidateKey(ctx, apiB, secretB); err != nil || res == nil || res.OrgID != orgB {
			t.Fatalf("state=%v active member orgB: got res=%v err=%v", state, res, err)
		}
	}

	// Remove the member from orgA only; orgB membership remains active.
	f.exec(`UPDATE accounts_organization_membership SET is_active = false WHERE user_id = $1 AND organization_id = $2`, userID, orgA)

	for _, state := range []columnState{columnsMissing, columnsPresent} {
		r := routingResolver(f.pool, state)
		if res, err := r.ValidateKey(ctx, apiA, secretA); err != nil || res != nil {
			t.Fatalf("state=%v removed member orgA must be denied: got res=%v err=%v", state, res, err)
		}
		if res, err := r.ValidateKey(ctx, apiB, secretB); err != nil || res == nil || res.OrgID != orgB {
			t.Fatalf("state=%v unaffected orgB must stay valid: got res=%v err=%v", state, res, err)
		}
		if res, err := r.ValidateKey(ctx, sysAPI, sysSecret); err != nil || res == nil || res.OrgID != orgA {
			t.Fatalf("state=%v system key must stay valid: got res=%v err=%v", state, res, err)
		}
	}

	// Deactivating the account denies personal keys across all organizations.
	f.exec(`UPDATE accounts_user SET is_active = false WHERE id = $1`, userID)
	for _, state := range []columnState{columnsMissing, columnsPresent} {
		r := routingResolver(f.pool, state)
		if res, err := r.ValidateKey(ctx, apiB, secretB); err != nil || res != nil {
			t.Fatalf("state=%v deactivated user orgB must be denied: got res=%v err=%v", state, res, err)
		}
	}
}
