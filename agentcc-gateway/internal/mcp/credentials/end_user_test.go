package credentials

import (
	"context"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/contracts/schematest"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
)

// An end user of an organization (X-Agentcc-End-User) is a fourth kind of
// principal beside a member, the organization's shared account and nobody: its
// cache key, its token fetch and its refusals are its own.

var keyEU1 = Key{OrgID: "org-a", EndUserID: "cust_42", ServerID: "issues"}

func TestEndUserKeyNamesExactlyOneOfUserEndUserOrShared(t *testing.T) {
	for name, tc := range map[string]struct {
		k  Key
		ok bool
	}{
		"end user":                 {keyEU1, true},
		"end user with a colon":    {Key{OrgID: "org-a", EndUserID: "a:b@c", ServerID: "issues"}, true},
		"user and end user":        {Key{OrgID: "org-a", UserID: "u1", EndUserID: "cust_42", ServerID: "issues"}, false},
		"shared and end user":      {Key{OrgID: "org-a", EndUserID: "cust_42", ServerID: "issues", Shared: true}, false},
		"end user outside the set": {Key{OrgID: "org-a", EndUserID: "a b", ServerID: "issues"}, false},
		"end user with a hash":     {Key{OrgID: "org-a", EndUserID: "#shared", ServerID: "issues"}, false},
		"end user too long":        {Key{OrgID: "org-a", EndUserID: strings.Repeat("a", 129), ServerID: "issues"}, false},
		"member":                   {keyA1, true},
	} {
		if got := tc.k.valid(); got != tc.ok {
			t.Errorf("%s: valid = %v, want %v", name, got, tc.ok)
		}
	}
}

func TestEndUserSlotIsOutsideEveryOtherKindsAlphabet(t *testing.T) {
	c := &TokenCache{prefix: "p:"}
	if got, want := c.RedisKey(keyEU1), "p:mtok:{org-a}:eu:cust_42:issues"; got != want {
		t.Fatalf("RedisKey = %q, want %q", got, want)
	}
	// No member id and no shared slot can spell an end user's slot.
	if userIDPattern.MatchString("eu:cust_42") {
		t.Fatal("a member id can spell an end user's slot")
	}
	if c.RedisKey(keyEU1) == c.RedisKey(SharedKey("org-a", "issues")) || c.RedisKey(keyEU1) == c.RedisKey(keyA1) {
		t.Fatal("an end user's key equals another kind's")
	}
}

func TestEndUserTokenFetchSendsEndUserAndNoUserID(t *testing.T) {
	d := newFakeDjango(t)
	clock := newTestClock()
	r, _ := testResolver(t, d, nil, "", clock)
	d.give(keyEU1, "eu-test-token-1", clock.now().Add(time.Hour), 3)
	auth, ref, den := r.resolveEndUser(context.Background(), "cust_42", "org-a", "issues")
	if den != nil || bearerOf(auth) != "eu-test-token-1" {
		t.Fatalf("end user's credential: %q, %v", bearerOf(auth), den)
	}
	if ref.Source != mcp.CredentialUser || ref.Ref != "end_user:cust_42" {
		t.Fatalf("credential ref %+v", ref)
	}
	bodies := d.sentBodies()
	if len(bodies) != 1 || bodies[0]["end_user"] != "cust_42" {
		t.Fatalf("Django was sent %v, want end_user cust_42", bodies)
	}
	if _, has := bodies[0]["user_id"]; has {
		t.Fatalf("the request carries user_id beside end_user: %v", bodies[0])
	}
}

func TestEndUserAuthRequiredCarriesNoLink(t *testing.T) {
	d := newFakeDjango(t)
	r, _ := testResolver(t, d, nil, "", newTestClock())
	for _, refusal := range []string{RefusalNoCredential, RefusalNeedsReauth, RefusalRevoked, RefusalExpired} {
		d.refuse(keyEU1, refusal, testConnectHost+ConnectStartPath("issues"))
		auth, _, den := r.resolveEndUser(context.Background(), "cust_42", "org-a", "issues")
		if auth != nil || den == nil || den.Code != mcp.CodeAuthRequired {
			t.Fatalf("%s: %v %v, want auth_required", refusal, auth, den)
		}
		obj := errorObject(t, den)
		if errs := schematest.ValidateDef(t, "mcp-denial-v1.schema.json", "Error", obj); len(errs) > 0 {
			t.Fatalf("%s: auth_required breaks mcp-denial-v1 $defs/Error: %v", refusal, errs)
		}
		meta, _ := obj["metadata"].(map[string]any)
		if _, leaked := meta["connect_url"]; leaked {
			t.Fatalf("%s: a link reached an end user's auth_required: %v", refusal, meta)
		}
		if meta["connect_required"] != "end_user" {
			t.Fatalf("%s: metadata %v, want connect_required end_user", refusal, meta)
		}
		if strings.Contains(den.Message, "http") {
			t.Fatalf("%s: the message carries a link: %q", refusal, den.Message)
		}
	}
}

func TestEndUserTokenSealedForOneEndUserOpensForNoOther(t *testing.T) {
	redis, prefix := testRedis(t)
	clock := newTestClock()
	cache := NewTokenCache(redis, testCodec(t), CacheOptions{Prefix: prefix, Now: clock.now})
	tok := Token{AccessToken: "eu-test-token-2", ExpiresAt: clock.now().Add(time.Hour), CredentialVersion: 1}
	if err := cache.Put(context.Background(), keyEU1, tok); err != nil {
		t.Fatal(err)
	}
	other := Key{OrgID: "org-a", EndUserID: "cust_43", ServerID: "issues"}
	if got, ok, _ := cache.Get(context.Background(), other); ok {
		t.Fatalf("another end user read %v", got)
	}
	if _, ok, _ := cache.Get(context.Background(), keyEU1); !ok {
		t.Fatal("the end user cannot read its own token")
	}
}

// Revoking one end user's connection purges that end user's slot and nothing
// else: not a member's token, not another end user's, not the organization's
// shared account, and none of the epochs or fences that cover the whole server.
func TestPurgeOfOneEndUserLeavesEveryOtherSlotAndFence(t *testing.T) {
	redis, prefix := testRedis(t)
	clock := newTestClock()
	d := newFakeDjango(t)
	r, cache := testResolver(t, d, redis, prefix, clock)
	ctx := context.Background()
	eu2 := Key{OrgID: "org-a", EndUserID: "cust_43", ServerID: "issues"}
	shared := SharedKey("org-a", "issues")
	for _, k := range []Key{keyEU1, eu2, keyA1, shared} {
		tok := Token{AccessToken: "eu-purge-token-" + k.slotUser(), ExpiresAt: clock.now().Add(time.Hour), CredentialVersion: 1}
		if err := cache.Put(ctx, k, tok); err != nil {
			t.Fatal(err)
		}
	}
	cached := func(k Key) bool { _, ok, _ := cache.Get(ctx, k); return ok }
	rdb := redis.Redis()
	fences := []string{cache.personalServerEpochKey(keyEU1), cache.sharedEpochKey(shared), cache.pushedRevokedKey(shared)}
	before := make([]string, len(fences))
	for i, key := range fences {
		before[i] = rdb.Get(ctx, key).Val()
	}

	n, err := r.PurgeCredentials(ctx, "org-a", "eu:cust_42", "issues")
	if err != nil || n != 1 {
		t.Fatalf("purging end user cust_42 = %d, %v, want 1, nil", n, err)
	}
	if cached(keyEU1) {
		t.Fatal("the purged end user's token survived")
	}
	if !cached(eu2) || !cached(keyA1) || !cached(shared) {
		t.Fatalf("a purge of one end user dropped another slot: end user 2 %v member %v shared %v", cached(eu2), cached(keyA1), cached(shared))
	}
	for i, key := range fences {
		if got := rdb.Get(ctx, key).Val(); got != before[i] {
			t.Errorf("a purge of one end user moved the server-wide fence %s: %q -> %q", key, before[i], got)
		}
	}
	if members := rdb.SMembers(ctx, cache.indexKey("org-a", "issues")).Val(); len(members) != 2 {
		t.Fatalf("the index names %v, want the member and the other end user", members)
	}
}

// A purge names an end user only by a well-formed slot.
func TestPurgeOfAnEndUserRefusesMalformedIds(t *testing.T) {
	redis, prefix := testRedis(t)
	r, _ := testResolver(t, newFakeDjango(t), redis, prefix, newTestClock())
	for _, bad := range []string{"eu:", "eu:a b", "eu:fau_member", "eu:#shared", "eu:" + strings.Repeat("a", 129)} {
		if _, err := r.PurgeCredentials(context.Background(), "org-a", bad, "issues"); !errors.Is(err, mcp.ErrInvalidCredentialKey) {
			t.Errorf("%q: %v, want ErrInvalidCredentialKey", bad, err)
		}
	}
}
