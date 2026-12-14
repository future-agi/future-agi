package auth

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
)

// The platform's accounts/tests/test_api_key_hash.py pins the same vector.
const (
	vectorPepper = "pepper-for-tests"
	vectorSecret = "0123456789abcdef0123456789abcdef"
	vectorDigest = "h1$a6d22dca8c4fcf01cf6f462c16a423a33f2b564966a42598f9f3c41a2a4a6f5e"
)

func TestKeyHashMatchesThePlatform(t *testing.T) {
	if got := keyHash([]byte(vectorPepper), vectorSecret); got != vectorDigest {
		t.Fatalf("keyHash = %q, want %q", got, vectorDigest)
	}
	if got := keyHash(nil, vectorSecret); got != "" {
		t.Fatalf("no pepper: %q", got)
	}
	if got := keyHash([]byte(vectorPepper), ""); got != "" {
		t.Fatalf("no secret: %q", got)
	}
}

func TestSecretMatches(t *testing.T) {
	pepper := []byte(vectorPepper)
	other := []byte("another-pepper")
	cases := []struct {
		name                    string
		stored, hash, presented string
		pepper                  []byte
		want                    bool
	}{
		{"plaintext", vectorSecret, "", vectorSecret, nil, true},
		{"plaintext, wrong secret", vectorSecret, "", "wrong", pepper, false},
		{"plaintext decides over a stale hash", vectorSecret, keyHash(pepper, "old"), "old", pepper, false},
		{"plaintext decides over a matching hash", vectorSecret, vectorDigest, vectorSecret, nil, true},
		{"hash only", "", vectorDigest, vectorSecret, pepper, true},
		{"hash only, wrong secret", "", vectorDigest, "wrong", pepper, false},
		{"hash only, no pepper", "", vectorDigest, vectorSecret, nil, false},
		{"hash only, another pepper", "", vectorDigest, vectorSecret, other, false},
		{"neither stored", "", "", vectorSecret, pepper, false},
		{"empty presented, plaintext", vectorSecret, "", "", pepper, false},
		{"empty presented, nothing stored", "", "", "", pepper, false},
		{"empty presented, hash only", "", vectorDigest, "", pepper, false},
	}
	for _, tc := range cases {
		if got := secretMatches(tc.stored, tc.hash, tc.presented, tc.pepper); got != tc.want {
			t.Errorf("%s: secretMatches = %v, want %v", tc.name, got, tc.want)
		}
	}
}

// Every reading of a key pair, against PostgreSQL: plaintext keys as before,
// hash-only keys with the pepper, and a wrong secret refused before anything
// else about the key shows.
func TestValidateKeyChecksTheStoredSecretOrHash(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	pepper := []byte(vectorPepper)

	resolver := func(state columnState, p []byte) *PGResolver {
		r := routingResolver(pool, state)
		r.pepper = p
		return r
	}
	valid := func(r *PGResolver, api, secret string) {
		t.Helper()
		res, err := r.ValidateKey(ctx, api, secret)
		if err != nil || res == nil || res.OrgID != org {
			t.Fatalf("ValidateKey = %+v, %v; want the key", res, err)
		}
	}
	invalid := func(r *PGResolver, api, secret string) {
		t.Helper()
		res, err := r.ValidateKey(ctx, api, secret)
		if err != nil || res != nil {
			t.Fatalf("ValidateKey = %+v, %v; want an invalid key", res, err)
		}
	}
	hashOnly := func(api, secret string) {
		f.exec(`UPDATE accounts_orgapikey SET secret_key = '', secret_hash = $1 WHERE api_key = $2`,
			keyHash(pepper, secret), api)
	}

	for _, state := range []columnState{columnsUnknown, columnsPresent} {
		for _, p := range [][]byte{nil, pepper} {
			r := resolver(state, p)
			// A plaintext key, with or without a hash beside it.
			api, secret := f.key("user", org, &ws, nil)
			valid(r, api, secret)
			invalid(r, api, "wrong")
			invalid(r, api, "")
			f.exec(`UPDATE accounts_orgapikey SET secret_hash = $1 WHERE api_key = $2`, keyHash(pepper, secret), api)
			valid(r, api, secret)
			// The plaintext decides: a hash of another secret opens nothing.
			f.exec(`UPDATE accounts_orgapikey SET secret_hash = $1 WHERE api_key = $2`, keyHash(pepper, "old"), api)
			invalid(r, api, "old")
			valid(r, api, secret)
		}

		// A hash-only key: valid with the pepper, invalid without it.
		api, secret := f.key("ingest", org, &ws, nil)
		hashOnly(api, secret)
		valid(resolver(state, pepper), api, secret)
		invalid(resolver(state, pepper), api, "wrong")
		invalid(resolver(state, pepper), api, "")
		invalid(resolver(state, nil), api, secret)
		invalid(resolver(state, []byte("another-pepper")), api, secret)

		// A row with neither a secret nor a hash.
		api, _ = f.key("user", org, &ws, nil)
		f.exec(`UPDATE accounts_orgapikey SET secret_key = '' WHERE api_key = $1`, api)
		invalid(resolver(state, pepper), api, "")
		invalid(resolver(state, pepper), api, "anything")
	}

	// A wrong secret does not reveal that the key has expired.
	r := resolver(columnsPresent, pepper)
	for _, store := range []string{"plaintext", "hash"} {
		api, secret := f.key("system", org, &ws, nil)
		if store == "hash" {
			hashOnly(api, secret)
		}
		f.exec(`UPDATE accounts_orgapikey SET expires_at = $1 WHERE api_key = $2`, time.Now().Add(-time.Hour), api)
		invalid(r, api, "wrong")
		if _, err := r.ValidateKey(ctx, api, secret); !errors.Is(err, ErrKeyExpired) {
			t.Fatalf("%s: expired key with its secret: %v", store, err)
		}
	}

	// A coding agent's key stays invalid here with its right secret.
	api, secret := f.key(keyTypeCodingAgent, org, &ws, nil)
	invalid(r, api, secret)
	hashOnly(api, secret)
	invalid(r, api, secret)

	// Deleted keys are not found.
	api, secret = f.key("user", org, &ws, nil)
	f.exec(`UPDATE accounts_orgapikey SET deleted = true WHERE api_key = $1`, api)
	invalid(r, api, secret)
}

// Without the hash column (a schema before the platform's migration, or one
// rolled back), plaintext keys still validate with a pepper set, and the
// missing column never reads as the agent column missing.
func TestValidateKeyWithoutTheHashColumn(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	agent := f.agent(org, &ws, false)
	plain, plainSecret := f.key("ingest", org, &ws, &agent)
	hashed, hashedSecret := f.key("user", org, &ws, nil)
	f.exec(`UPDATE accounts_orgapikey SET secret_key = '', secret_hash = $1 WHERE api_key = $2`,
		keyHash([]byte(vectorPepper), hashedSecret), hashed)
	f.exec(`ALTER TABLE accounts_orgapikey DROP COLUMN secret_hash`)

	r := routingResolver(pool, columnsPresent)
	r.pepper = []byte(vectorPepper)
	res, err := r.ValidateKey(ctx, plain, plainSecret)
	if err != nil || res == nil || res.SimulationAgent.ID != agent || res.columnsMissing {
		t.Fatalf("plaintext key = %+v, %v", res, err)
	}
	if res, err := r.ValidateKey(ctx, hashed, hashedSecret); err != nil || res != nil {
		t.Fatalf("row without a secret = %+v, %v; want an invalid key", res, err)
	}
	if r.columns.state() != columnsPresent {
		t.Fatalf("routing column state = %v, want present", r.columns.state())
	}

	// Both optional columns gone: the old statement, still by the plaintext.
	f.exec(`ALTER TABLE accounts_orgapikey DROP COLUMN simulation_agent_id`)
	res, err = r.ValidateKey(ctx, plain, plainSecret)
	if err != nil || res == nil || !res.columnsMissing {
		t.Fatalf("plaintext key without either column = %+v, %v", res, err)
	}
	if res, err := r.ValidateKey(ctx, plain, "wrong"); err != nil || res != nil {
		t.Fatalf("wrong secret without either column = %+v, %v", res, err)
	}
}
