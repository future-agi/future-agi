package responses

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// dirBackend keeps responses in a folder on disk, so that a restart keeps
// them. Their bodies are read from there; memory holds the rest.
type dirBackend struct {
	dir *statedir.Dir
	// saving orders the writes of one record; see save.
	saving [64]sync.Mutex
}

// dirRecord is a response's header line in the folder; its body follows.
type dirRecord struct {
	ID                  string    `json:"id"`
	OrgID               string    `json:"org_id"`
	ContinuationBinding string    `json:"continuation_binding,omitempty"`
	CreatedAt           time.Time `json:"created_at"`
	ExpiresAt           time.Time `json:"expires_at"`
	// Readable is false for an answer that GET must not return: one whose
	// checks had not passed, or a background answer that was not finished.
	Readable bool `json:"readable,omitempty"`
}

// NewDirStore creates a store that keeps responses in dir over a restart. A
// response that dir has no room for is kept in memory only.
func NewDirStore(dir *statedir.Dir, ttl time.Duration) *Store {
	s := NewStore(ttl)
	s.dir = &dirBackend{dir: dir}
	now := time.Now()
	dir.Load(func(_ string, header []byte) bool {
		var r dirRecord
		if json.Unmarshal(header, &r) != nil || r.ID == "" {
			return true
		}
		if now.After(r.ExpiresAt) {
			return false
		}
		s.responses[storeKey{orgID: r.OrgID, id: r.ID}] = &StoredResponse{
			ContinuationBinding: r.ContinuationBinding,
			ID:                  r.ID,
			OrgID:               r.OrgID,
			CreatedAt:           r.CreatedAt,
			ExpiresAt:           r.ExpiresAt,
			bodyOnDisk:          r.Readable,
		}
		return true
	})
	return s
}

func (k storeKey) recordName() string {
	return statedir.Name(k.orgID, k.id)
}

// save makes the disk hold what the store holds for key now. The writes of
// one key take turns and each looks the record up first, so the last one
// leaves the current state, whatever order the changes came in.
func (s *Store) save(key storeKey) error {
	name := key.recordName()
	turn := &s.dir.saving[int(name[0])%len(s.dir.saving)]
	turn.Lock()
	defer turn.Unlock()

	s.mu.RLock()
	r := s.responses[key]
	s.mu.RUnlock()
	if r == nil || r.deleted {
		// A tombstone stops answers that are on their way to this process,
		// so it need not outlive it.
		return s.dir.dir.Delete(name)
	}
	if r.bodyOnDisk {
		return nil
	}
	// Only this process can ask the provider for a background answer, which
	// needs the credentials of the request. After a restart GET answers 404,
	// not an unfinished answer that never changes.
	pending := r.Refresh != nil
	record := dirRecord{
		ID:                  r.ID,
		OrgID:               r.OrgID,
		ContinuationBinding: r.ContinuationBinding,
		CreatedAt:           r.CreatedAt,
		ExpiresAt:           r.ExpiresAt,
		Readable:            len(r.Body) > 0 && !pending,
	}
	header, err := json.Marshal(record)
	if err != nil {
		return err
	}
	body := r.Body
	if !record.Readable {
		body = nil
	}
	if err := s.dir.dir.Put(name, header, body); err != nil {
		return err
	}
	if !record.Readable {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.responses[key] == r {
		stored := *r
		stored.Body, stored.bodyOnDisk = nil, true
		s.responses[key] = &stored
	}
	return nil
}

// saveOrKeepInMemory is save for a response the store has accepted already:
// without the disk it is still kept until the next restart.
func (s *Store) saveOrKeepInMemory(key storeKey) {
	if err := s.save(key); err != nil {
		slog.Warn("a stored response is kept in memory only: a restart loses it", "error", err)
	}
}

// readFromDir returns r with its body. Nil means it was deleted meanwhile.
func (s *Store) readFromDir(r *StoredResponse) (*StoredResponse, error) {
	_, body, err := s.dir.dir.Get(storeKey{orgID: r.OrgID, id: r.ID}.recordName())
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("responses store get: %w", err)
	}
	read := *r
	read.Body, read.bodyOnDisk = body, false
	return &read, nil
}
