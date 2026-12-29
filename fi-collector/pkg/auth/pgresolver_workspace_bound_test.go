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

			t.Run("usable_own_workspace_accepted_for_user_key", func(t *testing.T) {
				api, sec := f.key("user", org, &usableWS, nil)
				res, err := r.ValidateKey(ctx, api, sec)
				if err != nil {
					t.Fatalf("unexpected error: %v", err)
				}
				if res == nil || res.WorkspaceID != usableWS {
					t.Fatalf("got res=%+v, want WorkspaceID=%s", res, usableWS)
				}
			})

			for _, tc := range []struct {
				name string
				ws   string
			}{
				{name: "deleted_workspace", ws: deletedWS},
				{name: "inactive_workspace", ws: inactiveWS},
				{name: "other_org_workspace", ws: otherOrgWS},
				{name: "missing_workspace", ws: missingWS},
			} {
				// A key limited to a workspace is invalid once that
				// workspace is unusable.
				t.Run(tc.name+"_rejected_for_user_key", func(t *testing.T) {
					ws := tc.ws
					api, sec := f.key("user", org, &ws, nil)
					res, err := r.ValidateKey(ctx, api, sec)
					if err != nil {
						t.Fatalf("unexpected error: %v", err)
					}
					if res != nil {
						t.Fatalf("expected nil result for unusable bound workspace, got %+v", res)
					}
				})
				// The system key's workspace is only a default: it falls
				// back to the organization's default workspace.
				t.Run(tc.name+"_falls_back_to_default_for_system_key", func(t *testing.T) {
					ws := tc.ws
					api, sec := f.key("system", org, &ws, nil)
					res, err := r.ValidateKey(ctx, api, sec)
					if err != nil {
						t.Fatalf("unexpected error: %v", err)
					}
					if res == nil || res.OrgID != org || res.WorkspaceID != defaultWS {
						t.Fatalf("got res=%+v, want org %s default WorkspaceID=%s", res, org, defaultWS)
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
