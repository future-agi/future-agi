package credits

import (
	"context"
	"fmt"
	"sync"

	"github.com/redis/go-redis/v9"
)

type OrgCreditSnapshot struct {
	OrgID           string `json:"org_id"`
	GrantedMicros   int64  `json:"granted_micros"`
	SpentMicros     int64  `json:"spent_micros"`
	HeldMicros      int64  `json:"held_micros"`
	AvailableMicros int64  `json:"available_micros"`
	Version         int64  `json:"version"`
}

type OrgCreditSyncStore struct {
	rdb  redis.Cmdable
	mu   sync.Mutex
	orgs map[string]*orgCreditRecord
}

type orgCreditRecord struct {
	grantedMicros int64
	spentMicros   int64
	holds         map[string]int64
	version       int64
}

var applyGrantLua = redis.NewScript(`
local key = KEYS[1]
local newGranted = tonumber(ARGV[1])
local newVer = tonumber(ARGV[2])
local curVer = tonumber(redis.call('HGET', key, 'version') or '0')
if newVer < curVer then
  return {0, curVer, tonumber(redis.call('HGET', key, 'granted_micros') or '0')}
end
redis.call('HSET', key, 'granted_micros', tostring(newGranted), 'version', tostring(newVer))
return {1, newVer, newGranted}
`)

func NewOrgCreditSyncStore(rdb redis.Cmdable) *OrgCreditSyncStore {
	return &OrgCreditSyncStore{
		rdb:  rdb,
		orgs: make(map[string]*orgCreditRecord),
	}
}

func (s *OrgCreditSyncStore) ApplyGrantedPush(ctx context.Context, orgID string, grantedMicros, version int64) (OrgCreditSnapshot, bool, error) {
	if orgID == "" {
		return OrgCreditSnapshot{}, false, fmt.Errorf("orgID is required")
	}
	if grantedMicros < 0 || version < 0 {
		return OrgCreditSnapshot{}, false, fmt.Errorf("grantedMicros and version must be non-negative")
	}
	if s.rdb != nil {
		res, err := applyGrantLua.Run(ctx, s.rdb, []string{"credits:org:" + orgID}, grantedMicros, version).Int64Slice()
		if err != nil {
			return OrgCreditSnapshot{}, false, err
		}
		applied := len(res) > 0 && res[0] == 1
		snap, err := s.Snapshot(ctx, orgID)
		return snap, applied, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, ok := s.orgs[orgID]
	if !ok {
		rec = &orgCreditRecord{holds: make(map[string]int64)}
		s.orgs[orgID] = rec
	}
	if version < rec.version {
		return s.snapshotLocked(orgID, rec), false, nil
	}
	rec.grantedMicros = grantedMicros
	rec.version = version
	return s.snapshotLocked(orgID, rec), true, nil
}

func (s *OrgCreditSyncStore) Hold(_ context.Context, orgID, holdID string, amountMicros int64) (bool, OrgCreditSnapshot) {
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, ok := s.orgs[orgID]
	if !ok {
		return false, OrgCreditSnapshot{OrgID: orgID}
	}
	snap := s.snapshotLocked(orgID, rec)
	if amountMicros <= 0 {
		return true, snap
	}
	if snap.AvailableMicros < amountMicros {
		return false, snap
	}
	rec.holds[holdID] = amountMicros
	return true, s.snapshotLocked(orgID, rec)
}

func (s *OrgCreditSyncStore) Settle(_ context.Context, orgID, holdID string, actualMicros int64) OrgCreditSnapshot {
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, ok := s.orgs[orgID]
	if !ok {
		return OrgCreditSnapshot{OrgID: orgID}
	}
	delete(rec.holds, holdID)
	if actualMicros > 0 {
		rec.spentMicros += actualMicros
	}
	return s.snapshotLocked(orgID, rec)
}

func (s *OrgCreditSyncStore) Snapshot(ctx context.Context, orgID string) (OrgCreditSnapshot, error) {
	if s.rdb != nil {
		vals, err := s.rdb.HGetAll(ctx, "credits:org:"+orgID).Result()
		if err != nil {
			return OrgCreditSnapshot{}, err
		}
		var granted, spent, ver int64
		fmt.Sscanf(vals["granted_micros"], "%d", &granted)
		fmt.Sscanf(vals["spent_micros"], "%d", &spent)
		fmt.Sscanf(vals["version"], "%d", &ver)
		avail := granted - spent
		if avail < 0 {
			avail = 0
		}
		return OrgCreditSnapshot{
			OrgID:           orgID,
			GrantedMicros:   granted,
			SpentMicros:     spent,
			AvailableMicros: avail,
			Version:         ver,
		}, nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, ok := s.orgs[orgID]
	if !ok {
		return OrgCreditSnapshot{OrgID: orgID}, nil
	}
	return s.snapshotLocked(orgID, rec), nil
}

func (s *OrgCreditSyncStore) snapshotLocked(orgID string, rec *orgCreditRecord) OrgCreditSnapshot {
	var held int64
	for _, v := range rec.holds {
		held += v
	}
	avail := rec.grantedMicros - rec.spentMicros - held
	if avail < 0 {
		avail = 0
	}
	return OrgCreditSnapshot{
		OrgID:           orgID,
		GrantedMicros:   rec.grantedMicros,
		SpentMicros:     rec.spentMicros,
		HeldMicros:      held,
		AvailableMicros: avail,
		Version:         rec.version,
	}
}
