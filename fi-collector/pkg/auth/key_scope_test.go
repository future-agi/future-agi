package auth

import (
	"context"
	"errors"
	"log/slog"
	"testing"
	"time"

	"github.com/google/uuid"
)

func strPtr(s string) *string { return &s }

func TestKeyScopeAllowsIngest(t *testing.T) {
	tests := []struct {
		name  string
		scope *string
		want  bool
	}{
		{name: "nil", scope: nil, want: true},
		{name: "empty", scope: strPtr(""), want: true},
		{name: "full", scope: strPtr("full"), want: true},
		{name: "observe_read", scope: strPtr("observe:read"), want: false},
		{name: "evaluations_run", scope: strPtr("evaluations:run"), want: false},
		{name: "unknown_future", scope: strPtr("billing:write"), want: false},
		{name: "uppercase_full", scope: strPtr("FULL"), want: false},
		{name: "padded_full", scope: strPtr(" full "), want: false},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			if got := keyScopeAllowsIngest(tc.scope); got != tc.want {
				t.Fatalf("keyScopeAllowsIngest(%v) = %v, want %v", tc.scope, got, tc.want)
			}
		})
	}
}

func TestValidateKeyScopeAndRetirementHashed(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	f := routingFixture{t: t, pool: pool}

	if _, err := pool.Exec(ctx, `
		ALTER TABLE accounts_orgapikey ALTER COLUMN secret_key TYPE text;
		ALTER TABLE accounts_orgapikey ADD COLUMN secret_key_hash varchar(128) NULL;
		ALTER TABLE accounts_orgapikey ADD COLUMN scope varchar(32) NULL DEFAULT 'full';
		ALTER TABLE accounts_orgapikey ADD COLUMN retired_at timestamptz NULL;
	`); err != nil {
		t.Fatalf("alter test table: %v", err)
	}

	orgID := uuid.NewString()
	wsID := f.workspace(orgID, true, true, false)
	userID := f.ensureActiveUser(orgID)
	retiredAt := time.Now().Add(-time.Minute)

	insertHashed := func(name string, scope *string, retired *time.Time, expires *time.Time) string {
		apiKey := name + "-" + uuid.NewString()
		f.exec(`INSERT INTO accounts_orgapikey
			(id, name, api_key, secret_key, secret_key_hash, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted, scope, retired_at, expires_at)
			VALUES ($1, $2, $3, 'enc::gAAAAopaque', $4, $5, 'user', true, $6, $7, now(), now(), false, $8, $9, $10)`,
			uuid.NewString(), name, apiKey, goldenCurrentHash, orgID, userID, wsID, scope, retired, expires)
		return apiKey
	}

	nullScopeAPI := insertHashed("null-scope", nil, nil, nil)
	emptyScopeAPI := insertHashed("empty-scope", strPtr(""), nil, nil)
	fullScopeAPI := insertHashed("full-scope", strPtr("full"), nil, nil)
	observeReadAPI := insertHashed("observe-read", strPtr("observe:read"), nil, nil)
	evalsRunAPI := insertHashed("evals-run", strPtr("evaluations:run"), nil, nil)
	unknownScopeAPI := insertHashed("unknown-scope", strPtr("custom:narrow"), nil, nil)
	retiredAPI := insertHashed("retired-full", strPtr("full"), &retiredAt, nil)
	expiredAt := time.Now().Add(-time.Hour)
	expiredFullAPI := insertHashed("expired-full", strPtr("full"), nil, &expiredAt)

	matcher, err := newSecretMatcher(goldenPepper, goldenRetiredPepper)
	if err != nil {
		t.Fatalf("newSecretMatcher: %v", err)
	}

	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		resolver := routingResolver(pool, state)
		resolver.matcher = matcher

		for _, tc := range []struct {
			name   string
			apiKey string
			allow  bool
		}{
			{"null_scope", nullScopeAPI, true},
			{"empty_scope", emptyScopeAPI, true},
			{"full_scope", fullScopeAPI, true},
			{"observe_read", observeReadAPI, false},
			{"evaluations_run", evalsRunAPI, false},
			{"unknown_scope", unknownScopeAPI, false},
			{"retired_at_set", retiredAPI, false},
		} {
			res, err := resolver.ValidateKey(ctx, tc.apiKey, goldenSecret)
			if err != nil {
				t.Fatalf("state=%v %s: unexpected error %v", state, tc.name, err)
			}
			if tc.allow && (res == nil || res.OrgID != orgID || res.WorkspaceID != wsID) {
				t.Fatalf("state=%v %s: want valid result, got %+v", state, tc.name, res)
			}
			if !tc.allow && res != nil {
				t.Fatalf("state=%v %s: want refused (nil), got %+v", state, tc.name, res)
			}
		}

		res, err := resolver.ValidateKey(ctx, expiredFullAPI, goldenSecret)
		if !errors.Is(err, ErrKeyExpired) || res != nil {
			t.Fatalf("state=%v expired full key = (%+v, %v), want (nil, ErrKeyExpired)", state, res, err)
		}
	}
}

func TestValidateKeyScopeAndRetirementLegacyQuery(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	f := routingFixture{t: t, pool: pool}

	// Schema has scope and retired_at, but NOT secret_key_hash, forcing the
	// legacy WHERE k.api_key = $1 AND k.secret_key = $2 query path.
	if _, err := pool.Exec(ctx, `
		ALTER TABLE accounts_orgapikey ADD COLUMN scope varchar(32) NULL DEFAULT 'full';
		ALTER TABLE accounts_orgapikey ADD COLUMN retired_at timestamptz NULL;
	`); err != nil {
		t.Fatalf("alter test table: %v", err)
	}

	orgID := uuid.NewString()
	wsID := f.workspace(orgID, true, true, false)
	userID := f.ensureActiveUser(orgID)
	retiredAt := time.Now().Add(-time.Minute)

	insertLegacy := func(name string, scope *string, retired *time.Time) (string, string) {
		apiKey := name + "-" + uuid.NewString()
		secret := "sec-" + uuid.NewString()
		f.exec(`INSERT INTO accounts_orgapikey
			(id, name, api_key, secret_key, organization_id, type, enabled, user_id, workspace_id, created_at, updated_at, deleted, scope, retired_at)
			VALUES ($1, $2, $3, $4, $5, 'user', true, $6, $7, now(), now(), false, $8, $9)`,
			uuid.NewString(), name, apiKey, secret, orgID, userID, wsID, scope, retired)
		return apiKey, secret
	}

	nullAPI, nullSec := insertLegacy("null-scope", nil, nil)
	emptyAPI, emptySec := insertLegacy("empty-scope", strPtr(""), nil)
	fullAPI, fullSec := insertLegacy("full-scope", strPtr("full"), nil)
	observeAPI, observeSec := insertLegacy("observe-read", strPtr("observe:read"), nil)
	evalsAPI, evalsSec := insertLegacy("evals-run", strPtr("evaluations:run"), nil)
	retiredAPI, retiredSec := insertLegacy("retired-full", strPtr("full"), &retiredAt)

	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		resolver := routingResolver(pool, state)
		for _, tc := range []struct {
			name   string
			apiKey string
			secret string
			allow  bool
		}{
			{"null_scope", nullAPI, nullSec, true},
			{"empty_scope", emptyAPI, emptySec, true},
			{"full_scope", fullAPI, fullSec, true},
			{"observe_read", observeAPI, observeSec, false},
			{"evaluations_run", evalsAPI, evalsSec, false},
			{"retired_at_set", retiredAPI, retiredSec, false},
		} {
			res, err := resolver.ValidateKey(ctx, tc.apiKey, tc.secret)
			if err != nil {
				t.Fatalf("state=%v %s: unexpected error %v", state, tc.name, err)
			}
			if tc.allow && (res == nil || res.OrgID != orgID || res.WorkspaceID != wsID) {
				t.Fatalf("state=%v %s: want valid result, got %+v", state, tc.name, res)
			}
			if !tc.allow && res != nil {
				t.Fatalf("state=%v %s: want refused (nil), got %+v", state, tc.name, res)
			}
		}
	}
}

func TestKeyPolicyColumnsProbeAndPreMigrationFallback(t *testing.T) {
	pool := routingDatabase(t)
	ctx := context.Background()
	f := routingFixture{t: t, pool: pool}

	orgID := uuid.NewString()
	wsID := f.workspace(orgID, true, true, false)
	fullAPI, fullSec := f.key("user", orgID, &wsID, nil)

	dsn := pool.Config().ConnString()
	a, err := New(ctx, Config{PGWrite: dsn, PGRead: dsn}, nil, slog.Default())
	if err != nil {
		t.Fatal(err)
	}
	defer a.Close()

	// Pre-migration schema (no scope or retired_at columns): direct ValidateKey
	// before CheckRoutingColumns falls back cleanly on 42703 without SQL error.
	res, err := a.pg.ValidateKey(ctx, fullAPI, fullSec)
	if err != nil || res == nil || res.OrgID != orgID {
		t.Fatalf("pre-migration ValidateKey before probe = (%+v, %v)", res, err)
	}
	if a.columns.scopeState() != columnsMissing || a.columns.retiredAtState() != columnsMissing {
		t.Fatalf("expected missing states after 42703 fallback, got scope=%v retiredAt=%v",
			a.columns.scopeState(), a.columns.retiredAtState())
	}

	// Explicit probe confirms both columns absent.
	hasScope, hasRetiredAt, err := a.pg.KeyPolicyColumnsPresent(ctx)
	if err != nil || hasScope || hasRetiredAt {
		t.Fatalf("pre-migration KeyPolicyColumnsPresent = (%v, %v, %v), want (false, false, nil)",
			hasScope, hasRetiredAt, err)
	}

	// A column with the same name in another schema must not count.
	f.exec(`CREATE SCHEMA other`)
	f.exec(`CREATE TABLE other.accounts_orgapikey (scope varchar(32), retired_at timestamptz)`)
	hasScope, hasRetiredAt, err = a.pg.KeyPolicyColumnsPresent(ctx)
	if err != nil || hasScope || hasRetiredAt {
		t.Fatalf("other schema KeyPolicyColumnsPresent = (%v, %v, %v), want (false, false, nil)",
			hasScope, hasRetiredAt, err)
	}

	a.CheckRoutingColumns(ctx)
	if a.columns.scopeState() != columnsMissing || a.columns.retiredAtState() != columnsMissing {
		t.Fatalf("after pre-migration CheckRoutingColumns: scope=%v retiredAt=%v",
			a.columns.scopeState(), a.columns.retiredAtState())
	}
	if res, err := a.pg.ValidateKey(ctx, fullAPI, fullSec); err != nil || res == nil {
		t.Fatalf("pre-migration ValidateKey after probe = (%+v, %v)", res, err)
	}

	// Simulate migration 0051 landing live.
	f.exec(`ALTER TABLE accounts_orgapikey ADD COLUMN scope varchar(32) NULL DEFAULT 'full'`)
	f.exec(`ALTER TABLE accounts_orgapikey ADD COLUMN retired_at timestamptz NULL`)

	observeAPI, observeSec := f.key("user", orgID, &wsID, nil)
	f.exec(`UPDATE accounts_orgapikey SET scope = 'observe:read' WHERE api_key = $1`, observeAPI)
	retiredAPI, retiredSec := f.key("user", orgID, &wsID, nil)
	f.exec(`UPDATE accounts_orgapikey SET retired_at = now() WHERE api_key = $1`, retiredAPI)

	a.CheckRoutingColumns(ctx)
	if a.columns.scopeState() != columnsPresent || a.columns.retiredAtState() != columnsPresent {
		t.Fatalf("after post-migration CheckRoutingColumns: scope=%v retiredAt=%v",
			a.columns.scopeState(), a.columns.retiredAtState())
	}
	if res, err := a.pg.ValidateKey(ctx, observeAPI, observeSec); err != nil || res != nil {
		t.Fatalf("observe:read key after migration = (%+v, %v), want (nil, nil)", res, err)
	}
	if res, err := a.pg.ValidateKey(ctx, retiredAPI, retiredSec); err != nil || res != nil {
		t.Fatalf("retired key after migration = (%+v, %v), want (nil, nil)", res, err)
	}
	if res, err := a.pg.ValidateKey(ctx, fullAPI, fullSec); err != nil || res == nil {
		t.Fatalf("full key after migration = (%+v, %v), want valid", res, err)
	}

	// Simulate rollback dropping scope and retired_at: ValidateKey recovers cleanly.
	f.exec(`ALTER TABLE accounts_orgapikey DROP COLUMN scope`)
	f.exec(`ALTER TABLE accounts_orgapikey DROP COLUMN retired_at`)
	if res, err := a.pg.ValidateKey(ctx, fullAPI, fullSec); err != nil || res == nil {
		t.Fatalf("ValidateKey after rollback = (%+v, %v), want valid", res, err)
	}
	if a.columns.scopeState() != columnsMissing || a.columns.retiredAtState() != columnsMissing {
		t.Fatalf("after rollback: scope=%v retiredAt=%v, want missing",
			a.columns.scopeState(), a.columns.retiredAtState())
	}

	canceled, cancel := context.WithCancel(ctx)
	cancel()
	if _, _, err := a.pg.KeyPolicyColumnsPresent(canceled); err == nil {
		t.Fatal("canceled KeyPolicyColumnsPresent returned nil error")
	}
}
