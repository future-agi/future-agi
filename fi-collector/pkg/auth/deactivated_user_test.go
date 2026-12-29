package auth

import (
	"context"
	"testing"

	"github.com/google/uuid"
)

func (f routingFixture) user(org *string, isActive bool) string {
	id := uuid.NewString()
	f.exec(`INSERT INTO accounts_user VALUES ($1, $2, $3, $4, $5, now())`,
		id, "u-"+id[:8]+"@example.com", "User", isActive, org)
	return id
}

func (f routingFixture) membership(userID, org string, isActive, deleted bool) {
	f.exec(`INSERT INTO accounts_organization_membership VALUES ($1, $2, $3, $4, $5, $6, now())`,
		uuid.NewString(), userID, org, "Owner", isActive, deleted)
}

func (f routingFixture) userKey(keyType, org string, workspace *string, userID *string) (apiKey, secretKey string) {
	apiKey, secretKey = uuid.NewString(), uuid.NewString()
	f.exec(`INSERT INTO accounts_orgapikey VALUES ($1, $2, $3, $4, $5, $6, true, $7, $8, now(), now(), false, NULL, NULL, NULL)`,
		uuid.NewString(), "k", apiKey, secretKey, org, keyType, userID, workspace)
	return apiKey, secretKey
}

func TestValidateKeyRefusesDeactivatedUserKeys(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)

	activeUser := f.user(&org, true)
	f.membership(activeUser, org, true, false)
	activeAPI, activeSecret := f.userKey("user", org, &ws, &activeUser)

	inactiveUser := f.user(&org, false)
	f.membership(inactiveUser, org, true, false)
	inactiveAPI, inactiveSecret := f.userKey("user", org, &ws, &inactiveUser)

	missingUser := uuid.NewString()
	missingAPI, missingSecret := f.userKey("user", org, &ws, &missingUser)

	deactMember := f.user(&org, true)
	f.membership(deactMember, org, false, false)
	deactMemberAPI, deactMemberSecret := f.userKey("user", org, &ws, &deactMember)

	deletedMember := f.user(&org, true)
	f.membership(deletedMember, org, true, true)
	deletedMemberAPI, deletedMemberSecret := f.userKey("user", org, &ws, &deletedMember)

	for _, state := range []columnState{columnsUnknown, columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)

		res, err := r.ValidateKey(ctx, activeAPI, activeSecret)
		if err != nil || res == nil || res.UserID != activeUser {
			t.Fatalf("state %v: active user key = (%+v, %v), want UserID=%s", state, res, err, activeUser)
		}

		for _, tc := range []struct {
			name        string
			api, secret string
		}{
			{"globally-deactivated", inactiveAPI, inactiveSecret},
			{"missing-user", missingAPI, missingSecret},
			{"deactivated-org-membership", deactMemberAPI, deactMemberSecret},
			{"deleted-org-membership", deletedMemberAPI, deletedMemberSecret},
		} {
			if got, err := r.ValidateKey(ctx, tc.api, tc.secret); err != nil || got != nil {
				t.Errorf("state %v %s: ValidateKey = (%+v, %v), want (nil, nil)", state, tc.name, got, err)
			}
		}
	}
}

func TestValidateKeyRefusesSystemKeyWhenFoundingUserDeactivated(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	orgOff := uuid.NewString()
	wsOff := f.workspace(orgOff, true, true, false)
	founderOff := f.user(&orgOff, false)
	f.membership(founderOff, orgOff, false, false)
	offAPI, offSecret := f.userKey("system", orgOff, &wsOff, nil)

	orgOn := uuid.NewString()
	wsOn := f.workspace(orgOn, true, true, false)
	founderOn := f.user(&orgOn, true)
	f.membership(founderOn, orgOn, true, false)
	onAPI, onSecret := f.userKey("system", orgOn, &wsOn, nil)

	for _, state := range []columnState{columnsUnknown, columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		if got, err := r.ValidateKey(ctx, offAPI, offSecret); err != nil || got != nil {
			t.Errorf("state %v: deactivated founder system key = (%+v, %v), want (nil, nil)", state, got, err)
		}
		if got, err := r.ValidateKey(ctx, onAPI, onSecret); err != nil || got == nil {
			t.Errorf("state %v: active founder system key = (%+v, %v), want non-nil", state, got, err)
		}
	}
}

func TestValidateKeyStrictFailClosedParity(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	ctx := context.Background()

	// System keys of orgs with no founding user are accepted; see
	// TestValidateKeyAcceptsSystemKeyOfOrgWithoutFounder.

	// 2. System key whose founding user has no organization membership row -> refused.
	noMemOrg := uuid.NewString()
	noMemWS := f.workspace(noMemOrg, true, true, false)
	noMemFounder := uuid.NewString()
	f.exec(`INSERT INTO accounts_user (id, email, name, is_active, organization_id, created_at) VALUES ($1, $2, $3, true, $4, now() - interval '10 minutes')`,
		noMemFounder, "u-"+noMemFounder[:8]+"@example.com", "User", noMemOrg)
	noMemSysAPI, noMemSysSecret := f.userKey("system", noMemOrg, &noMemWS, nil)

	// 3. System key with user_id pointing to an active later user while founder is inactive -> refused.
	badFounderOrg := uuid.NewString()
	badFounderWS := f.workspace(badFounderOrg, true, true, false)
	deadFounder := uuid.NewString()
	activeLater := uuid.NewString()
	f.exec(`INSERT INTO accounts_user (id, email, name, is_active, organization_id, created_at) VALUES ($1, $2, $3, false, $4, now() - interval '10 minutes')`,
		deadFounder, "u-"+deadFounder[:8]+"@example.com", "User", badFounderOrg)
	f.exec(`INSERT INTO accounts_user (id, email, name, is_active, organization_id, created_at) VALUES ($1, $2, $3, true, $4, now())`,
		activeLater, "u-"+activeLater[:8]+"@example.com", "User", badFounderOrg)
	f.membership(activeLater, badFounderOrg, true, false)
	spoofSysAPI, spoofSysSecret := f.userKey("system", badFounderOrg, &badFounderWS, &activeLater)

	// 4. User key whose active user has no membership row in the key org and
	// whose own organization is another org -> refused. (A user whose own
	// organization is the key org and who has no membership row there at all
	// is a legacy account: owner_member_active accepts it, but no workspace
	// grant counts, so its keys are refused; see
	// pgresolver_workspace_grant_test.go.)
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	otherOrg := uuid.NewString()
	orphanUser := f.user(&otherOrg, true)
	f.membership(orphanUser, otherOrg, true, false)
	orphanUserAPI, orphanUserSecret := f.userKey("user", org, &ws, &orphanUser)

	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		for _, tc := range []struct {
			name   string
			api    string
			secret string
		}{
			{"system_founder_no_membership", noMemSysAPI, noMemSysSecret},
			{"system_with_active_user_id_but_inactive_founder", spoofSysAPI, spoofSysSecret},
			{"user_no_org_membership", orphanUserAPI, orphanUserSecret},
		} {
			if got, err := r.ValidateKey(ctx, tc.api, tc.secret); err != nil || got != nil {
				t.Errorf("state %v %s: ValidateKey = (%+v, %v), want (nil, nil)", state, tc.name, got, err)
			}
		}
	}
}

// An org made through "create additional organization" has no user whose own
// organization is that org. Its system key was accepted before the founder
// check and must stay accepted, in every column state.
func TestValidateKeyAcceptsSystemKeyOfOrgWithoutFounder(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	firstOrg := uuid.NewString()
	f.workspace(firstOrg, true, true, false)
	addOrg := uuid.NewString()
	addWS := f.workspace(addOrg, true, true, false)
	creator := f.user(&firstOrg, true)
	f.membership(creator, firstOrg, true, false)
	f.membership(creator, addOrg, true, false)
	addAPI, addSecret := f.userKey("system", addOrg, &addWS, nil)

	emptyOrg := uuid.NewString()
	emptyWS := f.workspace(emptyOrg, true, true, false)
	emptyAPI, emptySecret := f.userKey("system", emptyOrg, &emptyWS, nil)

	for _, state := range []columnState{columnsUnknown, columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		for _, tc := range []struct {
			name, org, api, secret string
		}{
			{"additional-org", addOrg, addAPI, addSecret},
			{"org-with-no-users", emptyOrg, emptyAPI, emptySecret},
		} {
			got, err := r.ValidateKey(ctx, tc.api, tc.secret)
			if err != nil || got == nil || got.OrgID != tc.org || got.KeyType != "system" {
				t.Errorf("state %v %s: ValidateKey = (%+v, %v), want system key of org %s", state, tc.name, got, err, tc.org)
			}
		}
	}
}
