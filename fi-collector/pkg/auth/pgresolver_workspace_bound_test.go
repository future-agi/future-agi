package auth

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
)

func TestValidateKey_BoundWorkspaceMustBeUsableAndOwnedByOrg(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	org := uuid.NewString()
	otherOrg := uuid.NewString()
	defaultWS := f.workspace(org, true, true, false)
	usableWS := f.workspace(org, false, true, false)
	deletedWS := f.workspace(org, false, true, true)
	inactiveWS := f.workspace(org, false, false, false)
	otherOrgWS := f.workspace(otherOrg, false, true, false)
	missingWS := uuid.NewString()

	for _, colCase := range []struct {
		name  string
		state columnState
	}{
		{name: "with_agent_query", state: columnsPresent},
		{name: "base_query", state: columnsMissing},
	} {
		t.Run(colCase.name, func(t *testing.T) {
			r := routingResolver(pool, colCase.state)

			t.Run("usable_own_workspace_accepted", func(t *testing.T) {
				api, sec := f.key("system", org, &usableWS, nil)
				res, err := r.ValidateKey(ctx, api, sec)
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if res == nil || res.WorkspaceID != usableWS {
					t.Fatalf("got res=%+v, want WorkspaceID=%s", res, usableWS)
				}
			})

			t.Run("unbound_key_uses_default_workspace", func(t *testing.T) {
				api, sec := f.key("system", org, nil, nil)
				res, err := r.ValidateKey(ctx, api, sec)
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if res == nil || res.WorkspaceID != defaultWS {
					t.Fatalf("got res=%+v, want default WorkspaceID=%s", res, defaultWS)
				}
			})

			for _, tc := range []struct {
				name string
				ws   string
			}{
				{name: "deleted_workspace_rejected", ws: deletedWS},
				{name: "inactive_workspace_rejected", ws: inactiveWS},
				{name: "other_org_workspace_rejected", ws: otherOrgWS},
				{name: "missing_workspace_rejected", ws: missingWS},
			} {
				t.Run(tc.name, func(t *testing.T) {
					ws := tc.ws
					api, sec := f.key("system", org, &ws, nil)
					res, err := r.ValidateKey(ctx, api, sec)
					if err != nil {
						t.Fatalf("unexpected error: %v", err)
					}
					if res != nil {
						t.Fatalf("expected nil result for unusable bound workspace, got %+v", res)
					}
				})
			}

			t.Run("expired_key_with_deleted_workspace_keeps_expired_error", func(t *testing.T) {
				api, sec := f.key("system", org, &deletedWS, nil)
				f.exec(`UPDATE accounts_orgapikey SET expires_at = $1 WHERE api_key = $2`, time.Now().Add(-time.Hour), api)
				res, err := r.ValidateKey(ctx, api, sec)
				if !errors.Is(err, ErrKeyExpired) || res != nil {
					t.Fatalf("got res=%+v err=%v, want ErrKeyExpired", res, err)
				}
			})
		})
	}
}
