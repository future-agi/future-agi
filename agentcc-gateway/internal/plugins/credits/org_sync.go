package credits

import (
	"context"
	"fmt"
	"sync"
	"time"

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
if newVer == curVer then
  local curGranted = tonumber(redis.call('HGET', key, 'granted_micros') or '0')
  if newGranted <= curGranted then
    return {0, curVer, curGranted}
  end
end
redis.call('HSET', key, 'granted_micros', tostring(newGranted), 'version', tostring(newVer))
return {1, newVer, newGranted}
`)

var holdCreditLua = redis.NewScript(`
local acctKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local amount = tonumber(ARGV[2])
local nowMs = tonumber(ARGV[3])
local expMs = tonumber(ARGV[4])

local granted = tonumber(redis.call('HGET', acctKey, 'granted_micros') or '0')
local spent = tonumber(redis.call('HGET', acctKey, 'spent_micros') or '0')
local ver = tonumber(redis.call('HGET', acctKey, 'version') or '0')

local entries = redis.call('HGETALL', holdsKey)
local held = 0
for i = 1, #entries, 2 do
  local k = entries[i]
  local raw = entries[i + 1]
  local sep = string.find(raw, ':', 1, true)
  local val = 0
  local exp = 0
  if sep then
    val = tonumber(string.sub(raw, 1, sep - 1)) or 0
    exp = tonumber(string.sub(raw, sep + 1)) or 0
  else
    val = tonumber(raw) or 0
  end
  if exp > 0 and exp <= nowMs then
    redis.call('HDEL', holdsKey, k)
  elseif k ~= holdID then
    held = held + val
  end
end

local avail = granted - spent - held
if avail < 0 then avail = 0 end
if amount <= 0 then
  return {1, granted, spent, held, avail, ver}
end
if avail < amount then
  return {0, granted, spent, held, avail, ver}
end

redis.call('HSET', holdsKey, holdID, tostring(amount) .. ':' .. tostring(expMs))
held = held + amount
avail = granted - spent - held
if avail < 0 then avail = 0 end
return {1, granted, spent, held, avail, ver}
`)

var settleCreditLua = redis.NewScript(`
local acctKey = KEYS[1]
local holdsKey = KEYS[2]
local holdID = ARGV[1]
local actual = tonumber(ARGV[2])
local nowMs = tonumber(ARGV[3])

local removed = redis.call('HDEL', holdsKey, holdID)
if removed == 1 and actual > 0 then
  redis.call('HINCRBY', acctKey, 'spent_micros', actual)
end

local granted = tonumber(redis.call('HGET', acctKey, 'granted_micros') or '0')
local spent = tonumber(redis.call('HGET', acctKey, 'spent_micros') or '0')
local ver = tonumber(redis.call('HGET', acctKey, 'version') or '0')

local entries = redis.call('HGETALL', holdsKey)
local held = 0
for i = 1, #entries, 2 do
  local k = entries[i]
  local raw = entries[i + 1]
  local sep = string.find(raw, ':', 1, true)
  local val = 0
  local exp = 0
  if sep then
    val = tonumber(string.sub(raw, 1, sep - 1)) or 0
    exp = tonumber(string.sub(raw, sep + 1)) or 0
  else
    val = tonumber(raw) or 0
  end
  if exp > 0 and exp <= nowMs then
    redis.call('HDEL', holdsKey, k)
  else
    held = held + val
  end
end

local avail = granted - spent - held
if avail < 0 then avail = 0 end
return {granted, spent, held, avail, ver}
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
	if version == rec.version && grantedMicros <= rec.grantedMicros {
		return s.snapshotLocked(orgID, rec), false, nil
	}
	rec.grantedMicros = grantedMicros
	rec.version = version
	return s.snapshotLocked(orgID, rec), true, nil
}

func (s *OrgCreditSyncStore) Hold(ctx context.Context, orgID, holdID string, amountMicros int64) (bool, OrgCreditSnapshot) {
	if s.rdb != nil {
		nowMs := time.Now().UnixMilli()
		expMs := nowMs + int64((5*time.Minute)/time.Millisecond)
		res, err := holdCreditLua.Run(
			ctx, s.rdb,
			[]string{"credits:org:" + orgID, "credits:org:" + orgID + ":holds"},
			holdID, amountMicros, nowMs, expMs,
		).Int64Slice()
		if err != nil || len(res) < 6 {
			return false, OrgCreditSnapshot{OrgID: orgID}
		}
		return res[0] == 1, OrgCreditSnapshot{
			OrgID:           orgID,
			GrantedMicros:   res[1],
			SpentMicros:     res[2],
			HeldMicros:      res[3],
			AvailableMicros: res[4],
			Version:         res[5],
		}
	}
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

func (s *OrgCreditSyncStore) Settle(ctx context.Context, orgID, holdID string, actualMicros int64) OrgCreditSnapshot {
	if s.rdb != nil {
		nowMs := time.Now().UnixMilli()
		res, err := settleCreditLua.Run(
			ctx, s.rdb,
			[]string{"credits:org:" + orgID, "credits:org:" + orgID + ":holds"},
			holdID, actualMicros, nowMs,
		).Int64Slice()
		if err != nil || len(res) < 5 {
			return OrgCreditSnapshot{OrgID: orgID}
		}
		return OrgCreditSnapshot{
			OrgID:           orgID,
			GrantedMicros:   res[0],
			SpentMicros:     res[1],
			HeldMicros:      res[2],
			AvailableMicros: res[3],
			Version:         res[4],
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	rec, ok := s.orgs[orgID]
	if !ok {
		return OrgCreditSnapshot{OrgID: orgID}
	}
	if _, existed := rec.holds[holdID]; existed {
		delete(rec.holds, holdID)
		if actualMicros > 0 {
			rec.spentMicros += actualMicros
		}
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

		var held int64
		nowMs := time.Now().UnixMilli()
		if holdMap, herr := s.rdb.HGetAll(ctx, "credits:org:"+orgID+":holds").Result(); herr == nil {
			for _, raw := range holdMap {
				var v, exp int64
				if n, _ := fmt.Sscanf(raw, "%d:%d", &v, &exp); n == 2 {
					if exp == 0 || exp > nowMs {
						held += v
					}
				} else if n, _ := fmt.Sscanf(raw, "%d", &v); n == 1 {
					held += v
				}
			}
		}

		avail := granted - spent - held
		if avail < 0 {
			avail = 0
		}
		return OrgCreditSnapshot{
			OrgID:           orgID,
			GrantedMicros:   granted,
			SpentMicros:     spent,
			HeldMicros:      held,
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
	for _, h := range rec.holds {
		held += h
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
