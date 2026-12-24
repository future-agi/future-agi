package files

import (
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

const (
	// maxOrgFiles is the most files one organization keeps in a folder: the
	// gateway holds the details of each in memory.
	maxOrgFiles = 50_000
	// dirRecordOverhead is room for a file's header line: its name and purpose
	// are bounded by the upload, and JSON writes a byte as six at most.
	dirRecordOverhead = 2 * statedir.BlockBytes
)

var (
	// ErrStorageFull is returned when the files of all organizations together
	// leave no room for another one. Nothing is stored.
	ErrStorageFull = errors.New("the gateway's file storage is full")
	// ErrTooManyFiles is returned when an organization has Limits().MaxOrgFiles
	// files. Nothing is stored.
	ErrTooManyFiles = errors.New("organization has too many files")
)

// dirRecord is a file's header line in the folder.
type dirRecord struct {
	OrgID string            `json:"org_id"`
	Meta  models.FileObject `json:"meta"`
}

// NewDirStore creates a store that keeps files in dir until they are deleted:
// a restart keeps them, and only their metadata is in memory. One
// organization's files may take at most half of the space.
func NewDirStore(dir *statedir.Dir) *Store {
	s := NewStore()
	s.dir = dir
	share := dir.MaxBytes() / 2 / statedir.BlockBytes * statedir.BlockBytes
	s.limits = SharedLimits{MaxFileBytes: max(share-dirRecordOverhead, 0), MaxOrgBytes: share, MaxOrgFiles: maxOrgFiles}
	dir.LimitOwners(share, maxOrgFiles)
	dir.Load(func(_ string, header []byte) (string, error) {
		var r dirRecord
		if err := json.Unmarshal(header, &r); err != nil {
			return "", err
		}
		if r.Meta.ID == "" {
			return "", errors.New("a file without an id")
		}
		s.files[r.Meta.ID] = &StoredFile{Meta: r.Meta, OrgID: r.OrgID}
		return r.OrgID, nil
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
	name := statedir.Name(f.Meta.ID)
	err = s.dir.PutFor(f.OrgID, name, header, f.Content)
	switch {
	case err == nil:
	case errors.Is(err, statedir.ErrOwnerFull):
		return ErrOrgStorageFull
	case errors.Is(err, statedir.ErrOwnerRecords):
		return ErrTooManyFiles
	case errors.Is(err, statedir.ErrFull), errors.Is(err, statedir.ErrDiskFull):
		return ErrStorageFull
	default:
		_ = s.dir.Delete(name)
		return fmt.Errorf("file store upload: %w", err)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.dir.Size(name) == 0 {
		return fmt.Errorf("file store upload: %w", statedir.ErrOwnerRemoved) // meanwhile
	}
	s.files[f.Meta.ID] = &StoredFile{Meta: f.Meta, OrgID: f.OrgID}
	return nil
}

// openFromDir opens f's content. Nil means that f was deleted meanwhile.
func (s *Store) openFromDir(f *StoredFile) (*OpenFile, error) {
	_, body, err := s.dir.Open(statedir.Name(f.Meta.ID))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, fmt.Errorf("file store get: %w", err)
	}
	return &OpenFile{Meta: f.Meta, Size: body.Size, Content: body}, nil
}
