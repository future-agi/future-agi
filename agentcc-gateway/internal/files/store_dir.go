package files

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// ErrStorageFull is returned when the files of all organizations together
// leave no room for another one. Nothing is stored.
var ErrStorageFull = errors.New("the gateway's file storage is full")

// dirBackend keeps uploaded files in a folder on disk: a restart keeps them,
// and only their metadata is in memory. The Store's mutex guards orgBytes.
type dirBackend struct {
	dir      *statedir.Dir
	orgBytes map[string]int64
}

// dirRecord is a file's header line in the folder.
type dirRecord struct {
	OrgID string            `json:"org_id"`
	Meta  models.FileObject `json:"meta"`
}

// NewDirStore creates a store that keeps files in dir until they are deleted.
// One organization's files may take at most half of the space.
func NewDirStore(dir *statedir.Dir) *Store {
	s := NewStore()
	s.limits = SharedLimits{MaxFileBytes: dir.MaxBytes() / 2, MaxOrgBytes: dir.MaxBytes() / 2}
	s.dir = &dirBackend{dir: dir, orgBytes: make(map[string]int64)}
	dir.Load(func(_ string, header []byte) bool {
		var r dirRecord
		if json.Unmarshal(header, &r) == nil && r.Meta.ID != "" {
			s.files[r.Meta.ID] = &StoredFile{Meta: r.Meta, OrgID: r.OrgID}
			s.dir.orgBytes[r.OrgID] += int64(r.Meta.Bytes)
		}
		return true
	})
	return s
}

// uploadToDir writes f to disk before it is listed, so a caller never holds
// the id of a file that a restart would lose.
func (s *Store) uploadToDir(f *StoredFile) error {
	header, err := json.Marshal(dirRecord{OrgID: f.OrgID, Meta: f.Meta})
	if err != nil {
		return fmt.Errorf("file store upload: %w", err)
	}
	size := int64(len(f.Content))
	s.mu.Lock()
	if s.dir.orgBytes[f.OrgID]+size > s.limits.MaxOrgBytes {
		s.mu.Unlock()
		return ErrOrgStorageFull
	}
	s.dir.orgBytes[f.OrgID] += size
	s.mu.Unlock()

	name := statedir.Name(f.Meta.ID)
	err = s.dir.dir.Put(name, header, f.Content)

	s.mu.Lock()
	defer s.mu.Unlock()
	if err == nil {
		s.files[f.Meta.ID] = &StoredFile{Meta: f.Meta, OrgID: f.OrgID}
		return nil
	}
	s.dir.release(f.OrgID, size)
	if errors.Is(err, statedir.ErrFull) {
		return ErrStorageFull
	}
	_ = s.dir.dir.Delete(name)
	return fmt.Errorf("file store upload: %w", err)
}

// getFromDir reads f's content. Nil means that f was deleted meanwhile.
func (s *Store) getFromDir(f *StoredFile) (*StoredFile, error) {
	_, content, err := s.dir.dir.Get(statedir.Name(f.Meta.ID))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("file store get: %w", err)
	}
	return &StoredFile{Meta: f.Meta, OrgID: f.OrgID, Content: content}, nil
}

// deleteFromDir removes f from the disk. The caller holds the Store's mutex.
func (s *Store) deleteFromDir(f *StoredFile) error {
	if err := s.dir.dir.Delete(statedir.Name(f.Meta.ID)); err != nil {
		return fmt.Errorf("file store delete: %w", err)
	}
	s.dir.release(f.OrgID, int64(f.Meta.Bytes))
	return nil
}

func (b *dirBackend) release(orgID string, size int64) {
	if b.orgBytes[orgID] -= size; b.orgBytes[orgID] <= 0 {
		delete(b.orgBytes, orgID)
	}
}
