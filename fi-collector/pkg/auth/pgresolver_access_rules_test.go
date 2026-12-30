package auth

import (
	"context"
	"testing"

	"github.com/google/uuid"
)

func intPtr(v int) *int {
	return &v
}

func TestOrgMembershipLevel(t *testing.T) {
	cases := []struct {
		name  string
		role  string
		level *int
		want  int
	}{
		{name: "owner_legacy", role: "Owner", want: orgLevelOwner},
		{name: "admin_legacy", role: "Admin", want: orgLevelAdmin},
		{name: "member_legacy", role: "Member", want: orgLevelMember},
		{name: "member_lower", role: "member", want: orgLevelMember},
		{name: "operator_legacy", role: "Operator", want: orgLevelOperator},
		{name: "viewer_legacy", role: "Viewer", want: orgLevelViewer},
		{name: "workspace_viewer_legacy", role: "workspace_viewer", want: orgLevelViewer},
		{name: "workspace_admin_legacy", role: "workspace_admin", want: orgLevelMember},
		{name: "workspace_admin_level_8_pair", role: "workspace_admin", level: intPtr(orgLevelAdmin), want: orgLevelMember},
		{name: "explicit_viewer_level_overrides_role", role: "Member", level: intPtr(orgLevelViewer), want: orgLevelViewer},
		{name: "explicit_admin_level", role: "Member", level: intPtr(orgLevelAdmin), want: orgLevelAdmin},
		{name: "unknown_role_fails_closed", role: "unknown", want: orgLevelViewer},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := orgMembershipLevel(tc.role, tc.level); got != tc.want {
				t.Fatalf("orgMembershipLevel(%q, %v) = %d, want %d", tc.role, tc.level, got, tc.want)
			}
		})
	}
}

func TestWorkspaceMembershipWritable(t *testing.T) {
	cases := []struct {
		name  string
		role  string
		level *int
		want  bool
	}{
		{name: "level_admin", role: "workspace_admin", level: intPtr(orgLevelAdmin), want: true},
		{name: "lowered_role_caps_stale_level", role: "workspace_viewer", level: intPtr(orgLevelAdmin), want: false},
		{name: "level_member", role: "workspace_member", level: intPtr(orgLevelMember), want: true},
		{name: "level_operator", role: "workspace_operator", level: intPtr(orgLevelOperator), want: true},
		{name: "level_viewer", role: "workspace_member", level: intPtr(orgLevelViewer), want: false},
		{name: "legacy_member", role: "workspace_member", want: true},
		{name: "legacy_admin", role: "workspace_admin", want: true},
		{name: "legacy_viewer", role: "workspace_viewer", want: false},
		{name: "legacy_viewer_label", role: "Workspace Viewer", want: false},
		{name: "legacy_empty", role: "", want: false},
		{name: "legacy_unknown_fails_closed", role: "unknown_role", want: false},
		{name: "unknown_role_caps_stale_level", role: "unknown_role", level: intPtr(orgLevelAdmin), want: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := workspaceMembershipWritable(tc.role, tc.level); got != tc.want {
				t.Fatalf("workspaceMembershipWritable(%q, %v) = %v, want %v", tc.role, tc.level, got, tc.want)
			}
		})
	}
}

func TestValidateKeyRefusesOrgViewerPersonalKeys(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	ctx := context.Background()

	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)

	viewerUser := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Viewer', true, false, now())`,
		uuid.NewString(), viewerUser, org,
	)
	viewerBoundAPI, viewerBoundSec := f.userKey("user", org, &ws, &viewerUser)
	viewerUnboundAPI, viewerUnboundSec := f.userKey("user", org, nil, &viewerUser)

	wsViewerUser := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'workspace_viewer', true, false, now())`,
		uuid.NewString(), wsViewerUser, org,
	)
	wsViewerAPI, wsViewerSec := f.userKey("user", org, &ws, &wsViewerUser)

	member := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Member', true, false, now())`,
		uuid.NewString(), member, org,
	)
	// A bound key of an org Member writes only with a writable grant on its
	// workspace, as in Django's _key_workspace_permissions.
	f.grant(member, ws, intPtr(orgLevelMember), "workspace_member")
	memberAPI, memberSec := f.userKey("user", org, &ws, &member)

	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		for _, tc := range []struct {
			name, api, sec string
		}{
			{"viewer_bound", viewerBoundAPI, viewerBoundSec},
			{"viewer_unbound", viewerUnboundAPI, viewerUnboundSec},
			{"workspace_viewer_bound", wsViewerAPI, wsViewerSec},
		} {
			if res, err := r.ValidateKey(ctx, tc.api, tc.sec); err != nil || res != nil {
				t.Errorf("state=%v %s: got (%+v, %v), want (nil, nil)", state, tc.name, res, err)
			}
		}
		if res, err := r.ValidateKey(ctx, memberAPI, memberSec); err != nil || res == nil || res.WorkspaceID != ws {
			t.Errorf("state=%v member_bound: got (%+v, %v), want workspace %s", state, res, err, ws)
		}
	}
}

func TestValidateKeyUnboundPersonalKeyWorkspaceRules(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	ctx := context.Background()

	org := uuid.NewString()
	defaultWS := f.workspace(org, true, true, false)

	noWSUser := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Member', true, false, now())`,
		uuid.NewString(), noWSUser, org,
	)
	noWSAPI, noWSSec := f.userKey("user", org, nil, &noWSUser)

	adminUser := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Admin', true, false, now())`,
		uuid.NewString(), adminUser, org,
	)
	adminAPI, adminSec := f.userKey("user", org, nil, &adminUser)

	ownerUser := f.user(&org, true)
	f.exec(
		`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at) VALUES ($1, $2, $3, 'Owner', true, false, now())`,
		uuid.NewString(), ownerUser, org,
	)
	ownerAPI, ownerSec := f.userKey("user", org, nil, &ownerUser)

	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		if res, err := r.ValidateKey(ctx, noWSAPI, noWSSec); err != nil || res != nil {
			t.Errorf("state=%v member_no_workspace_membership: got (%+v, %v), want (nil, nil)", state, res, err)
		}
		if res, err := r.ValidateKey(ctx, adminAPI, adminSec); err != nil || res == nil || res.WorkspaceID != defaultWS {
			t.Errorf("state=%v admin_unbound_default_workspace: got (%+v, %v), want default workspace %s", state, res, err, defaultWS)
		}
		if res, err := r.ValidateKey(ctx, ownerAPI, ownerSec); err != nil || res == nil || res.WorkspaceID != defaultWS {
			t.Errorf("state=%v owner_unbound_default_workspace: got (%+v, %v), want default workspace %s", state, res, err, defaultWS)
		}
	}
}
