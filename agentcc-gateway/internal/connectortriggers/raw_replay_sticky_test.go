package connectortriggers

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestRawPayloadIdentityReplaySurvivesAgeAndCapacityPruning(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	now := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	s.Now = func() time.Time { return now }
	s.ReplayTTL = 1 * time.Hour

	ctx, ep := context.Background(), fixtureEndpoint(scope)
	_ = createSubscription(t, s, scope, "")

	v := rawVendor()
	v.Event = ep.Event
	secret := []byte("raw-webhook-signing-secret")
	body := []byte(fmt.Sprintf(`{"id":"ev-payload-1","type":%q,"data":{"k":"v"}}`, ep.Event))
	mac := hmac.New(sha256.New, secret)
	_, _ = mac.Write(body)
	sig := v.Prefix + hex.EncodeToString(mac.Sum(nil))

	makeReq := func() *http.Request {
		r := httptest.NewRequest(http.MethodPost, "/webhook", bytes.NewReader(body))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set(v.Header, sig)
		return r
	}

	ev1, err := ReadVerifiedEvent(httptest.NewRecorder(), makeReq(), v, secret, ep.ConnectorID, func() time.Time { return now })
	if err != nil {
		t.Fatalf("ReadVerifiedEvent failed: %v", err)
	}
	if !ev1.StickyReplay {
		t.Fatalf("expected raw vendor with payload identity to set StickyReplay=true")
	}

	ids1, dup1, err := s.Accept(ctx, ep, ev1)
	if err != nil || dup1 || len(ids1) != 1 {
		t.Fatalf("first Accept failed: ids=%v dup=%v err=%v", ids1, dup1, err)
	}

	// Advance past ReplayTTL and flood >10k evictable timestamped keys.
	now = now.Add(48 * time.Hour)
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		for i := 0; i < 10050; i++ {
			k := fmt.Sprintf(`["id","a","e","old","ts-%d"]`, i)
			state.Replays[k] = "d"
			state.ReplayAt[k] = now.Add(-20 * time.Minute)
		}
		return nil
	}); err != nil {
		t.Fatalf("Update failed: %v", err)
	}

	// Replay the exact captured request through ReadVerifiedEvent -> Accept.
	ev2, err := ReadVerifiedEvent(httptest.NewRecorder(), makeReq(), v, secret, ep.ConnectorID, func() time.Time { return now })
	if err != nil {
		t.Fatalf("replay ReadVerifiedEvent failed: %v", err)
	}
	ids2, dup2, err := s.Accept(ctx, ep, ev2)
	if err != nil || !dup2 || len(ids2) != 0 {
		t.Fatalf("duplicate raw-signature event after pruning started new job: ids=%v dup=%v err=%v", ids2, dup2, err)
	}
}

func TestHighVolumeActiveKeyStickyReplaysDoNotTriggerQueueFull(t *testing.T) {
	s, _, _, _, scope := subscriptionFixture()
	now := time.Date(2026, 12, 13, 12, 0, 0, 0, time.UTC)
	s.Now = func() time.Time { return now }

	ctx, ep := context.Background(), fixtureEndpoint(scope)
	_ = createSubscription(t, s, scope, "")

	// Seed 5,100 header-identity deliveries (10,200 sticky keys) on the active key epoch.
	if err := s.Update(ctx, scope.Org, func(state *State) error {
		if state.StickyReplays == nil {
			state.StickyReplays = map[string]bool{}
		}
		for i := 0; i < 5100; i++ {
			idKey := replayKey("id", ep, fmt.Sprintf("gh-%d", i))
			bodyKey := replayKey("digest", ep, fmt.Sprintf("dg-%d", i))
			state.Replays[idKey] = fmt.Sprintf("dg-%d", i)
			state.ReplayAt[idKey] = now
			state.StickyReplays[idKey] = true
			state.Replays[bodyKey] = fmt.Sprintf("dg-%d", i)
			state.ReplayAt[bodyKey] = now
			state.StickyReplays[bodyKey] = true
		}
		return nil
	}); err != nil {
		t.Fatalf("seeding >5000 active-key sticky deliveries should not fail: %v", err)
	}

	// Another unique delivery on the same key epoch must still succeed (not 503 trigger_queue_full).
	env := []byte(fmt.Sprintf(`{"event":%q,"connectorId":%q,"occurredAt":"2026-12-13T12:00:00Z","data":{"id":"gh-5101"}}`, ep.Event, ep.ConnectorID))
	sum := sha256.Sum256(env)
	ids, dup, err := s.Accept(ctx, ep, VerifiedEvent{
		ID:           "gh-5101",
		Digest:       hex.EncodeToString(sum[:]),
		Envelope:     env,
		DigestReplay: true,
		StickyReplay: true,
	})
	if err != nil || dup || len(ids) != 1 {
		t.Fatalf("expected delivery past 5000 sticky events to succeed, got ids=%v dup=%v err=%v", ids, dup, err)
	}
}
