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
		uuid.NewString(), userID, org, "member", isActive, deleted)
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
