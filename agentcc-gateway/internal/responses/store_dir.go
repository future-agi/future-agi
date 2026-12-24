package responses

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// dirBackend keeps responses in a folder on disk, so that a restart keeps
// them. Their bodies are read from there; memory holds the rest.
type dirBackend struct {
	dir *statedir.Dir
	// saving orders the writes of one record; see turn.
	saving [256]sync.Mutex

	unsavedMu sync.Mutex
	unsaved   int       // responses kept in memory only since unsavedAt
	unsavedAt time.Time // when the log last said so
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

// NewDirStore creates a store that keeps responses in dir over a restart. One
// organization's responses may take at most half of the space. A response that
// does not fit is kept in memory only.
func NewDirStore(dir *statedir.Dir, ttl time.Duration) *Store {
	s := NewStore(ttl)
	s.dir = &dirBackend{dir: dir}
	dir.LimitOwners(dir.MaxBytes()/2, 0)
	dir.Load(func(_ string, header []byte) (string, error) {
		var r dirRecord
		if err := json.Unmarshal(header, &r); err != nil {
			return "", err
		}
		if r.ID == "" {
			return "", errors.New("a response without an id")
		}
		// One that has expired is listed too: KeepClean removes it, and the start
		// does not wait for that.
		s.responses[storeKey{orgID: r.OrgID, id: r.ID}] = &StoredResponse{
			ContinuationBinding: r.ContinuationBinding,
			ID:                  r.ID,
			OrgID:               r.OrgID,
			CreatedAt:           r.CreatedAt,
			ExpiresAt:           r.ExpiresAt,
			bodyOnDisk:          r.Readable,
		}
		return r.OrgID, nil
	})
	return s
}

func (k storeKey) recordName() string {
	return statedir.Name(k.orgID, k.id)
}

// turn is the lock for the writes of one record.
func (b *dirBackend) turn(name string) *sync.Mutex {
	// A name is hex, so its first two letters are one byte.
	n, _ := strconv.ParseUint(name[:2], 16, 8)
	return &b.saving[n]
}

// save makes the disk hold what the store holds for key now. The writes of
// one key take turns and each looks the record up first, so the last one
// leaves the current state, whatever order the changes came in.
func (s *Store) save(key storeKey) error {
	name := key.recordName()
	turn := s.dir.turn(name)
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
	if r.bodyOnDisk || r.recorded {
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
	if err := s.dir.dir.PutFor(key.orgID, name, header, body); err != nil {
		if s.dir.dir.Size(name) > 0 {
			// The answer that this one replaced must not come back after a restart.
			err = errors.Join(err, s.dir.dir.Delete(name))
		}
		return err
	}
	if pending {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.responses[key] == r {
		stored := *r
		if record.Readable {
			stored.Body, stored.bodyOnDisk = nil, true
		} else {
			stored.recorded = true
		}
		s.responses[key] = &stored
	}
	return nil
}

// saveOrKeepInMemory is save for a response the store has accepted already:
// without the disk it is still kept until the next restart. The log says so
// once a minute at most.
func (s *Store) saveOrKeepInMemory(key storeKey) {
	err := s.save(key)
	if err == nil {
		return
	}
	if errors.Is(err, statedir.ErrOwnerRemoved) {
		s.mu.Lock()
		defer s.mu.Unlock()
		delete(s.responses, key)
		return
	}
	b := s.dir
	b.unsavedMu.Lock()
	defer b.unsavedMu.Unlock()
	b.unsaved++
	if time.Since(b.unsavedAt) < time.Minute {
		return
	}
	slog.Warn("stored responses are kept in memory only: a restart loses them", "responses", b.unsaved, "last_error", err)
	b.unsaved, b.unsavedAt = 0, time.Now()
}

// removeExpired removes the record of a response that cleanExpired took out of
// memory, unless a new response has taken its id.
func (s *Store) removeExpired(key storeKey) {
	name := key.recordName()
	turn := s.dir.turn(name)
	turn.Lock()
	defer turn.Unlock()

	s.mu.RLock()
	replaced := s.responses[key] != nil
	s.mu.RUnlock()
	if replaced {
		return
	}
	if err := s.dir.dir.Remove(name); err != nil {
		slog.Warn("an expired response cannot be removed from the disk", "error", err)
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
