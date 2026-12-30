package accountpool

import (
	"testing"
	"time"
)

// sharedReservations is a QuotaStore whose reservations every tracker on it sees, one per account.
type sharedReservations struct {
	QuotaStore
	held map[string]string // reservation ID by account ID
}

func (s *sharedReservations) ReserveQuota(accountID, _, _, reservationID string, _ int64, _ float64, _ int64, _ float64, _ time.Time, _ time.Duration) (bool, bool) {
	if s.held[accountID] != "" {
		return false, true
	}
	s.held[accountID] = reservationID
	return true, true
}

func (s *sharedReservations) ReleaseQuota(accountID, reservationID string) {
	if s.held[accountID] == reservationID {
		delete(s.held, accountID)
	}
}

func TestAccountPoolQuota_ReleaseForDropsAnotherReplicasReservation(t *testing.T) {
	files, err := NewFileStore("")
	if err != nil {
		t.Fatalf("NewFileStore: %v", err)
	}
	shared := &sharedReservations{QuotaStore: files, held: make(map[string]string)}
	replicaA, replicaB := NewQuotaTracker(), NewQuotaTracker()
	replicaA.SetStore(shared)
	replicaB.SetStore(shared)
	acct := &Account{ID: "acct-shared", DailyTokenCap: 100}

	id, ok := replicaA.Reserve(acct, 100, 0)
	if !ok || id == "" {
		t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
	}
	replicaB.Release(id)
	if _, ok := replicaB.Reserve(acct, 1, 0); ok {
		t.Fatal("Release dropped a reservation of another replica without its account")
	}
	replicaB.ReleaseFor(acct.ID, id)
	if _, ok := replicaB.Reserve(acct, 1, 0); !ok {
		t.Fatal("ReleaseFor kept the reservation of another replica")
	}
}

func TestAccountPoolQuota_ReleaseForDropsALocalReservation(t *testing.T) {
	q := NewQuotaTracker()
	acct := &Account{ID: "acct-local", DailyTokenCap: 100}
	id, ok := q.Reserve(acct, 100, 0)
	if !ok || id == "" {
		t.Fatalf("Reserve = (%q, %v), want a reservation", id, ok)
	}
	q.ReleaseFor(acct.ID, "unknown")
	if _, ok := q.Reserve(acct, 1, 0); ok {
		t.Fatal("releasing an unknown ID freed the reservation")
	}
	q.ReleaseFor(acct.ID, id)
	q.ReleaseFor(acct.ID, id) // again: no effect
	if _, ok := q.Reserve(acct, 1, 0); !ok {
		t.Fatal("ReleaseFor kept a local reservation")
	}
}
