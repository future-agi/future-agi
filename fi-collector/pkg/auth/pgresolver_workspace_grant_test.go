package auth

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"testing"

	"github.com/google/uuid"
)

// orgMember adds an active user of org with one org membership row and
// returns the user and membership ids.
func (f routingFixture) orgMember(org string, level *int, role string) (userID, membershipID string) {
	userID = f.user(&org, true)
	membershipID = uuid.NewString()
	f.exec(`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at, level) VALUES ($1, $2, $3, $4, true, false, now(), $5)`,
		membershipID, userID, org, role, level)
	return userID, membershipID
}

// grant adds an active workspace grant with no organization_membership link
// and returns its id.
func (f routingFixture) grant(userID, workspaceID string, level *int, role string) string {
	id := uuid.NewString()
	f.exec(`INSERT INTO accounts_workspacemembership (id, user_id, workspace_id, organization_membership_id, role, level, is_active, deleted) VALUES ($1, $2, $3, NULL, $4, $5, true, false)`,
		id, userID, workspaceID, role, level)
	return id
}

func TestValidateKeyWorkspaceGrantOfBoundPersonalKey(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	org := uuid.NewString()
	defaultWS := f.workspace(org, true, true, false)
	ws := f.workspace(org, false, true, false)
	otherWS := f.workspace(org, false, true, false)
	// A system key's founder: the earliest active user of org.
	f.orgMember(org, intPtr(15), "Owner")

	type keyCase struct {
		name    string
		api     string
		sec     string
		allowWS string // "" means refused
	}
	var cases []keyCase
	add := func(name string, allowWS string, keyType string, keyWS *string, userID *string) {
		api, sec := f.userKey(keyType, org, keyWS, userID)
		cases = append(cases, keyCase{name, api, sec, allowWS})
	}

	member, memberMembership := f.orgMember(org, intPtr(3), "Member")
	f.exec(`INSERT INTO accounts_workspacemembership VALUES ($1, $2, $3, $4, 'workspace_member', 3, true, false)`,
		uuid.NewString(), member, ws, memberMembership)
	add("org_member_with_member_grant", ws, "user", &ws, &member)

	viewerGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(viewerGrant, ws, intPtr(1), "workspace_viewer")
	add("org_member_with_viewer_grant", "", "user", &ws, &viewerGrant)

	noGrant, _ := f.orgMember(org, intPtr(3), "Member")
	add("org_member_without_grant", "", "user", &ws, &noGrant)

	inactive, _ := f.orgMember(org, intPtr(3), "Member")
	g := f.grant(inactive, ws, intPtr(3), "workspace_member")
	f.exec(`UPDATE accounts_workspacemembership SET is_active = false WHERE id = $1`, g)
	add("org_member_with_inactive_grant", "", "user", &ws, &inactive)

	deleted, _ := f.orgMember(org, intPtr(3), "Member")
	g = f.grant(deleted, ws, intPtr(3), "workspace_member")
	f.exec(`UPDATE accounts_workspacemembership SET deleted = true WHERE id = $1`, g)
	add("org_member_with_deleted_grant", "", "user", &ws, &deleted)

	otherWSGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(otherWSGrant, otherWS, intPtr(3), "workspace_member")
	add("org_member_with_grant_on_another_workspace", "", "user", &ws, &otherWSGrant)

	admin, _ := f.orgMember(org, intPtr(8), "Admin")
	add("org_admin_without_grant", ws, "user", &ws, &admin)

	owner, _ := f.orgMember(org, intPtr(15), "Owner")
	add("org_owner_without_grant", ws, "user", &ws, &owner)

	// level_or_legacy reads this stored pair as Member.
	wsAdminPair, _ := f.orgMember(org, intPtr(8), "workspace_admin")
	add("org_level8_workspace_admin_pair_without_grant", "", "user", &ws, &wsAdminPair)

	// An org Viewer's personal key is refused before any grant is read.
	orgViewer, _ := f.orgMember(org, intPtr(1), "Viewer")
	f.grant(orgViewer, ws, intPtr(3), "workspace_member")
	add("org_viewer_with_member_grant", "", "user", &ws, &orgViewer)

	orgViewerNoGrant, _ := f.orgMember(org, intPtr(1), "Viewer")
	add("org_viewer_without_grant", "", "user", &ws, &orgViewerNoGrant)

	wsAdmin, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(wsAdmin, ws, intPtr(8), "workspace_admin")
	add("org_member_with_workspace_admin_grant", ws, "user", &ws, &wsAdmin)

	legacyAdmin, _ := f.orgMember(org, nil, "Admin")
	add("legacy_org_admin_without_grant", ws, "user", &ws, &legacyAdmin)

	legacyMember, _ := f.orgMember(org, nil, "Member")
	add("legacy_org_member_without_grant", "", "user", &ws, &legacyMember)

	legacyViewerGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(legacyViewerGrant, ws, nil, "workspace_viewer")
	add("legacy_viewer_grant", "", "user", &ws, &legacyViewerGrant)

	// A role rewritten to viewer caps a stale writable level.
	staleLevelGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(staleLevelGrant, ws, intPtr(3), "workspace_viewer")
	add("member_level_grant_with_viewer_role", "", "user", &ws, &staleLevelGrant)

	legacyMemberGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(legacyMemberGrant, ws, nil, "workspace_member")
	add("legacy_member_grant", ws, "user", &ws, &legacyMemberGrant)

	// A grant linked to another org membership row does not count.
	linkedElsewhere, _ := f.orgMember(org, intPtr(3), "Member")
	f.exec(`INSERT INTO accounts_workspacemembership VALUES ($1, $2, $3, $4, 'workspace_member', 3, true, false)`,
		uuid.NewString(), linkedElsewhere, ws, uuid.NewString())
	add("grant_linked_to_another_membership", "", "user", &ws, &linkedElsewhere)
	add("grant_linked_to_another_membership_unbound_key", "", "user", nil, &linkedElsewhere)

	// Cross organization: a Member of org with a grant on ws, holding a key
	// of otherOrg bound to otherOrg's workspace with no grant there.
	otherOrg := uuid.NewString()
	otherOrgWS := f.workspace(otherOrg, true, true, false)
	f.exec(`INSERT INTO accounts_organization_membership (id, user_id, organization_id, role, is_active, deleted, created_at, level) VALUES ($1, $2, $3, 'Member', true, false, now(), 3)`,
		uuid.NewString(), member, otherOrg)
	crossAPI, crossSec := f.userKey("user", otherOrg, &otherOrgWS, &member)
	cases = append(cases, keyCase{"cross_org_key_without_grant_in_its_org", crossAPI, crossSec, ""})

	// System keys skip the grant check. An unbound personal key below org
	// Admin writes only to a workspace it holds a writable grant on.
	add("system_key_with_user_without_grant", ws, "system", &ws, &noGrant)
	add("unbound_personal_key_without_grant", "", "user", nil, &noGrant)
	unboundGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(unboundGrant, defaultWS, intPtr(3), "workspace_member")
	add("unbound_personal_key_with_default_workspace_grant", defaultWS, "user", nil, &unboundGrant)

	// One grant rule for bound and unbound keys: an operator-level grant on the
	// default workspace is read-only either way.
	operatorGrant, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(operatorGrant, defaultWS, intPtr(2), "workspace_operator")
	add("operator_grant_bound_key_on_default_workspace", "", "user", &defaultWS, &operatorGrant)
	add("operator_grant_unbound_key", "", "user", nil, &operatorGrant)

	// A legacy account (users.organization_id is org, no membership row)
	// passes owner_member_active. Django counts no grant without a membership
	// row, so its bound and unbound keys are refused, with or without a
	// writable grant.
	legacyAccount := f.user(&org, true)
	add("legacy_account_bound_key", "", "user", &ws, &legacyAccount)
	add("legacy_account_unbound_key", "", "user", nil, &legacyAccount)
	legacyWithGrant := f.user(&org, true)
	f.grant(legacyWithGrant, ws, intPtr(3), "workspace_member")
	f.grant(legacyWithGrant, defaultWS, intPtr(3), "workspace_member")
	add("legacy_account_with_writable_grant_bound_key", "", "user", &ws, &legacyWithGrant)
	add("legacy_account_with_writable_grant_unbound_key", "", "user", nil, &legacyWithGrant)

	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		for _, tc := range cases {
			res, err := r.ValidateKey(ctx, tc.api, tc.sec)
			if err != nil {
				t.Fatalf("state=%v %s: unexpected error %v", state, tc.name, err)
			}
			if tc.allowWS == "" && res != nil {
				t.Errorf("state=%v %s: want refused (nil), got %+v", state, tc.name, res)
			}
			if tc.allowWS != "" && (res == nil || res.WorkspaceID != tc.allowWS) {
				t.Errorf("state=%v %s: want accepted in %s, got %+v", state, tc.name, tc.allowWS, res)
			}
		}
	}
}

// The personal-key write decision (orgMembershipLevel for the org level,
// workspaceGrantWritable for the grant) copies levels, role strings and rules
// from the platform; this pins each copy to the platform source so drift
// fails here.
func TestOwnerWorkspaceWriteQueryMatchesPlatformRule(t *testing.T) {
	read := func(parts ...string) string {
		t.Helper()
		raw, err := os.ReadFile(filepath.Join(append([]string{"..", "..", "..", "futureagi"}, parts...)...))
		if err != nil {
			t.Skip("platform source not checked out")
		}
		return string(raw)
	}
	levels := read("tfc", "constants", "levels.py")
	roles := read("tfc", "constants", "roles.py")
	membership := read("accounts", "models", "organization_membership.py")
	authn := read("accounts", "authentication.py")
	squash := func(s string) string { return strings.Join(strings.Fields(s), " ") }
	block := func(src, start string) string {
		t.Helper()
		m := regexp.MustCompile(`(?s)` + regexp.QuoteMeta(start) + `\n(.*?)\n    [\]}]`).FindStringSubmatch(src)
		if m == nil {
			t.Fatalf("%q not found in the platform source", start)
		}
		return m[1]
	}

	level := func(name string) int {
		t.Helper()
		m := regexp.MustCompile(`(?m)^    ` + name + ` = (\d+)$`).FindStringSubmatch(levels)
		if m == nil {
			t.Fatalf("Level.%s not found in levels.py", name)
		}
		var v int
		fmt.Sscan(m[1], &v)
		return v
	}
	admin, owner := level("ADMIN"), level("OWNER")
	wsViewer, wsMember, wsAdmin := level("WORKSPACE_VIEWER"), level("WORKSPACE_MEMBER"), level("WORKSPACE_ADMIN")

	roleValue := map[string]string{}
	for _, m := range regexp.MustCompile(`(?m)^    (\w+) = "([^"]+)", "[^"]*"$`).FindAllStringSubmatch(roles, -1) {
		roleValue[m[1]] = m[2]
	}
	var writable []string
	for _, m := range regexp.MustCompile(`(?m)^\s+OrganizationRoles\.(\w+),$`).FindAllStringSubmatch(block(roles, "WRITE_ACCESS_ROLES = ["), -1) {
		v, ok := roleValue[m[1]]
		if !ok {
			t.Fatalf("OrganizationRoles.%s not found in roles.py", m[1])
		}
		writable = append(writable, "'"+v+"'")
	}
	if len(writable) == 0 {
		t.Fatal("WRITE_ACCESS_ROLES is empty in roles.py")
	}

	// Legacy org roles and whether level_or_legacy reads each as Admin or Owner.
	legacyIsAdmin := map[string]bool{}
	wsAdminRole := roleValue["WORKSPACE_ADMIN"]
	for _, m := range regexp.MustCompile(`(?m)^\s+"([^"]+)": (\w+),$`).FindAllStringSubmatch(block(levels, "ORG_STRING_TO_LEVEL = {"), -1) {
		legacyIsAdmin[m[1]] = m[2] == "ADMIN" || m[2] == "OWNER"
	}
	if isAdmin, ok := legacyIsAdmin[wsAdminRole]; wsAdminRole == "" || !ok || isAdmin {
		t.Fatalf("ORG_STRING_TO_LEVEL[%q] reads as Admin or is missing; orgMembershipLevel reads that pair as not Admin", wsAdminRole)
	}

	// The platform rule's shape, which the query's CASE arms follow.
	for _, c := range []struct{ file, src, want string }{
		{"organization_membership.py", membership, "level == Level.ADMIN and role == OrganizationRoles.WORKSPACE_ADMIN"},
		{"organization_membership.py", membership, "if self.level is None: return Level.ORG_STRING_TO_LEVEL.get(self.role, 0)"},
		{"authentication.py", authn, "When(level=Level.WORKSPACE_VIEWER, then=False)"},
		{"authentication.py", authn, "level__in=(Level.WORKSPACE_MEMBER, Level.WORKSPACE_ADMIN)"},
		{"authentication.py", authn, "default=Q(role__in=RolePermissions.WRITE_ACCESS_ROLES)"},
		{"authentication.py", authn, "can_write = org_level in (Level.ADMIN, Level.OWNER) or bool(grant_writable)"},
	} {
		if !strings.Contains(squash(c.src), squash(c.want)) {
			t.Errorf("%s no longer has %q; update workspaceGrantWritable and orgMembershipLevel to match", c.file, c.want)
		}
	}

	// The org level is read once, by orgMembershipLevel.
	if orgLevelAdmin != admin || orgLevelOwner != owner {
		t.Errorf("orgLevelAdmin/orgLevelOwner = %d/%d, platform gives %d/%d", orgLevelAdmin, orgLevelOwner, admin, owner)
	}
	for role, isAdmin := range legacyIsAdmin {
		if got := orgMembershipLevel(role, nil) >= orgLevelAdmin; got != isAdmin {
			t.Errorf("orgMembershipLevel(%q, nil) reads Admin or Owner = %v, level_or_legacy gives %v", role, got, isAdmin)
		}
	}
	if got := orgMembershipLevel(wsAdminRole, intPtr(admin)); got >= orgLevelAdmin {
		t.Errorf("orgMembershipLevel(%q, %d) = %d, want below Admin as level_or_legacy reads it", wsAdminRole, admin, got)
	}

	// The grant is decided once, by workspaceGrantWritable, for bound and
	// unbound keys.
	if orgLevelViewer != wsViewer || orgLevelMember != wsMember || orgLevelAdmin != wsAdmin {
		t.Errorf("workspace levels viewer/member/admin = %d/%d/%d, platform gives %d/%d/%d",
			orgLevelViewer, orgLevelMember, orgLevelAdmin, wsViewer, wsMember, wsAdmin)
	}
	var goWritable []string
	for role := range grantWriteRoles {
		goWritable = append(goWritable, "'"+role+"'")
	}
	sort.Strings(goWritable)
	sort.Strings(writable)
	if strings.Join(goWritable, ",") != strings.Join(writable, ",") {
		t.Errorf("grantWriteRoles = %v, WRITE_ACCESS_ROLES gives %v", goWritable, writable)
	}
	// The role-text cap: it never makes a WRITE_ACCESS_ROLES role read-only, and
	// the texts the platform reads as Workspace Viewer stay read-only.
	for role := range grantWriteRoles {
		if workspaceSeatTextLevel(role) <= orgLevelViewer {
			t.Errorf("workspaceSeatTextLevel(%q) reads Viewer; the role is in WRITE_ACCESS_ROLES", role)
		}
	}
	for _, role := range []string{roleValue["WORKSPACE_VIEWER"], roleValue["MEMBER_VIEW_ONLY"], "unknown_role", ""} {
		if workspaceSeatTextLevel(role) != orgLevelViewer {
			t.Errorf("workspaceSeatTextLevel(%q) = %d, the platform's seat_text_level gives Viewer", role, workspaceSeatTextLevel(role))
		}
	}
	seat := read("accounts", "models", "workspace.py")
	if want := "min(seat.level_or_legacy, seat_text_level(seat.role), Level.WORKSPACE_ADMIN)"; !strings.Contains(seat, want) {
		t.Errorf("workspace.py no longer has %q; update workspaceMembershipWritable to match", want)
	}
	for _, c := range []struct {
		role  string
		level *int
		want  bool
	}{
		{roleValue["WORKSPACE_MEMBER"], intPtr(wsViewer), false},
		{roleValue["WORKSPACE_MEMBER"], intPtr(wsMember), true},
		{roleValue["WORKSPACE_ADMIN"], intPtr(wsAdmin), true},
		{roleValue["WORKSPACE_OPERATOR"], intPtr(level("WORKSPACE_OPERATOR")), false},
		{roleValue["WORKSPACE_MEMBER"], nil, true},
		{roleValue["WORKSPACE_OPERATOR"], nil, false},
		{roleValue["WORKSPACE_VIEWER"], intPtr(wsMember), false},
	} {
		if got := workspaceGrantWritable(c.role, c.level); got != c.want {
			t.Errorf("workspaceGrantWritable(%q, %v) = %v, want %v", c.role, c.level, got, c.want)
		}
	}
}

func TestValidateKeyRefusesBoundKeyAfterDemotionToViewer(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	user, _ := f.orgMember(org, intPtr(3), "Member")
	g := f.grant(user, ws, intPtr(3), "workspace_member")
	api, sec := f.userKey("user", org, &ws, &user)

	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		if res, err := r.ValidateKey(ctx, api, sec); err != nil || res == nil || res.WorkspaceID != ws {
			t.Fatalf("state=%v before demotion: got res=%+v err=%v", state, res, err)
		}
	}
	// The demotion endpoint writes level 1 and role workspace_viewer.
	f.exec(`UPDATE accounts_workspacemembership SET level = 1, role = 'workspace_viewer' WHERE id = $1`, g)
	for _, state := range []columnState{columnsPresent, columnsMissing} {
		r := routingResolver(pool, state)
		if res, err := r.ValidateKey(ctx, api, sec); err != nil || res != nil {
			t.Fatalf("state=%v after demotion: got res=%+v err=%v, want (nil, nil)", state, res, err)
		}
	}
}

// A failing grant query is an infrastructure error. It must not flip the
// shared key-column state that keeps scope and retirement checks on.
func TestValidateKeyGrantQueryErrorKeepsKeyColumnChecks(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()
	f.exec(`ALTER TABLE accounts_orgapikey ADD COLUMN scope varchar(32) NULL DEFAULT 'full'`)
	f.exec(`ALTER TABLE accounts_orgapikey ADD COLUMN retired_at timestamptz NULL`)

	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	user, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(user, ws, intPtr(3), "workspace_member")
	api, sec := f.userKey("user", org, &ws, &user)
	unboundAPI, unboundSec := f.userKey("user", org, nil, &user)
	scopedAPI, scopedSec := f.userKey("user", org, &ws, &user)
	f.exec(`UPDATE accounts_orgapikey SET scope = 'observe:read' WHERE api_key = $1`, scopedAPI)
	retiredAPI, retiredSec := f.userKey("user", org, &ws, &user)
	f.exec(`UPDATE accounts_orgapikey SET retired_at = now() WHERE api_key = $1`, retiredAPI)

	r := routingResolver(pool, columnsPresent)
	r.columns.setScope(columnsPresent)
	r.columns.setRetiredAt(columnsPresent)
	for name, k := range map[string][2]string{"bound": {api, sec}, "unbound": {unboundAPI, unboundSec}} {
		if res, err := r.ValidateKey(ctx, k[0], k[1]); err != nil || res == nil {
			t.Fatalf("%s key before the column drop: got res=%+v err=%v", name, res, err)
		}
	}

	f.exec(`ALTER TABLE accounts_workspacemembership DROP COLUMN organization_membership_id`)
	// The unbound key goes first so each grant-error wrap is checked on its own.
	for _, k := range []struct{ name, api, sec string }{
		{"unbound", unboundAPI, unboundSec},
		{"bound", api, sec},
	} {
		if res, err := r.ValidateKey(ctx, k.api, k.sec); err == nil || res != nil {
			t.Fatalf("%s key grant query error: got res=%+v err=%v, want an error", k.name, res, err)
		}
		if r.columns.scopeState() != columnsPresent || r.columns.retiredAtState() != columnsPresent {
			t.Fatalf("%s key: key-column state changed: scope=%v retiredAt=%v",
				k.name, r.columns.scopeState(), r.columns.retiredAtState())
		}
	}
	if res, err := r.ValidateKey(ctx, scopedAPI, scopedSec); err != nil || res != nil {
		t.Fatalf("scoped key: got res=%+v err=%v, want (nil, nil)", res, err)
	}
	if res, err := r.ValidateKey(ctx, retiredAPI, retiredSec); err != nil || res != nil {
		t.Fatalf("retired key: got res=%+v err=%v, want (nil, nil)", res, err)
	}
}

// A schema without the grant level column decides bound and unbound keys from
// the grant's role, and one without the grant table reads as no grant.
func TestValidateKeyGrantLegacySchema(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	org := uuid.NewString()
	defaultWS := f.workspace(org, true, true, false)
	ws := f.workspace(org, false, true, false)
	member, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(member, ws, intPtr(3), "workspace_member")
	f.grant(member, defaultWS, intPtr(3), "workspace_member")
	viewer, _ := f.orgMember(org, intPtr(3), "Member")
	f.grant(viewer, ws, intPtr(3), "workspace_viewer")
	memberAPI, memberSec := f.userKey("user", org, &ws, &member)
	unboundAPI, unboundSec := f.userKey("user", org, nil, &member)
	viewerAPI, viewerSec := f.userKey("user", org, &ws, &viewer)

	check := func(step, name, api, sec, allowWS string) {
		t.Helper()
		res, err := routingResolver(pool, columnsPresent).ValidateKey(ctx, api, sec)
		if err != nil {
			t.Fatalf("%s %s: unexpected error %v", step, name, err)
		}
		if allowWS == "" && res != nil {
			t.Errorf("%s %s: want refused (nil), got %+v", step, name, res)
		}
		if allowWS != "" && (res == nil || res.WorkspaceID != allowWS) {
			t.Errorf("%s %s: want accepted in %s, got %+v", step, name, allowWS, res)
		}
	}

	f.exec(`ALTER TABLE accounts_workspacemembership DROP COLUMN level`)
	check("no level column", "member grant bound key", memberAPI, memberSec, ws)
	check("no level column", "member grant unbound key", unboundAPI, unboundSec, defaultWS)
	check("no level column", "viewer grant bound key", viewerAPI, viewerSec, "")

	f.exec(`DROP TABLE accounts_workspacemembership`)
	check("no grant table", "member bound key", memberAPI, memberSec, "")
	check("no grant table", "member unbound key", unboundAPI, unboundSec, "")
}

// Through the real authenticator: a demoted Viewer's bound key gets 401 over
// HTTP and never reaches the ingest handler (which creates projects), and a
// cached key is dropped at its next refresh.
func TestValidateKeyDemotedViewerRefusedOverHTTP(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()

	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	user, _ := f.orgMember(org, intPtr(3), "Member")
	g := f.grant(user, ws, intPtr(3), "workspace_member")
	api, sec := f.userKey("user", org, &ws, &user)

	dsn := pool.Config().ConnString()
	a, err := New(ctx, Config{PGWrite: dsn, PGRead: dsn}, nil, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	defer a.Close()

	reached := 0
	h := a.HTTPMiddleware(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		reached++
		w.WriteHeader(http.StatusOK)
	}))
	send := func() int {
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", nil)
		req.Header.Set("X-Api-Key", api)
		req.Header.Set("X-Secret-Key", sec)
		req.Header.Set("X-Project-Name", "viewer-made-project")
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Code
	}

	if code := send(); code != http.StatusOK || reached != 1 {
		t.Fatalf("member key: code=%d reached=%d, want 200 and 1", code, reached)
	}

	// Demote while the key is cached; the next refresh drops it.
	f.exec(`UPDATE accounts_workspacemembership SET level = 1, role = 'workspace_viewer' WHERE id = $1`, g)
	a.refreshKey(ctx, api, sec)
	if _, err := a.Authenticate(ctx, api, sec); !errors.Is(err, ErrUnauthenticated) {
		t.Fatalf("after refresh: Authenticate err=%v, want ErrUnauthenticated", err)
	}
	if code := send(); code != http.StatusUnauthorized || reached != 1 {
		t.Fatalf("demoted key: code=%d reached=%d, want 401 and handler not reached", code, reached)
	}
}
