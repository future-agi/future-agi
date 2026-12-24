package files

import (
	"bytes"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// DefaultFileTTL is how long files are retained in a shared Redis store.
const DefaultFileTTL = 7 * 24 * time.Hour

// SharedLimits bounds what a store in Redis or in a folder keeps. Every gateway
// replica uses the same Redis, so one large file, or one organization's uploads,
// must not be able to stall it or fill it for everyone else.
type SharedLimits struct {
	// MaxFileBytes is the largest file the store accepts.
	MaxFileBytes int64
	// MaxOrgBytes is the most that one organization keeps in the store at
	// once: file content in Redis, space on the disk in a folder. Deleted and
	// expired files no longer count.
	MaxOrgBytes int64
	// MaxOrgFiles is the most files one organization keeps in a folder.
	MaxOrgFiles int
}

// DefaultSharedLimits applies to NewRedisStore and NewRedisStoreWithTTL.
var DefaultSharedLimits = SharedLimits{MaxFileBytes: 8 << 20, MaxOrgBytes: 64 << 20}

// maxSharedMetadataBytes bounds the filename and purpose a shared store keeps
// with a file, so no part of an upload reaches Redis unbounded. The stored
// metadata also counts against the organization's quota.
const maxSharedMetadataBytes = 4 << 10

var (
	// ErrFileTooLarge is returned for a file over the shared store's MaxFileBytes.
	ErrFileTooLarge = errors.New("file is larger than the shared file store accepts")
	// ErrOrgStorageFull is returned when storing a file would put its
	// organization over the shared store's MaxOrgBytes. Nothing is stored.
	ErrOrgStorageFull = errors.New("organization file storage is full")
)

// StoreError reports a shared file-store backend failure without naming Redis
// keys, file IDs, file contents, or raw backend error text.
type StoreError struct {
	Op          string
	CircuitOpen bool
}

func (e *StoreError) Error() string {
	if e.CircuitOpen {
		return "file store " + e.Op + ": redis unavailable (circuit open)"
	}
	return "file store " + e.Op + ": redis operation failed"
}

// StoredFile holds file metadata and content.
type StoredFile struct {
	Meta    models.FileObject
	OrgID   string
	Content []byte
}

// OpenFile is a stored file to send: Content gives Size bytes, from the disk
// piece by piece when the store keeps them there. The caller closes it.
type OpenFile struct {
	Meta    models.FileObject
	Size    int64
	Content io.ReadCloser
}

// Store is a thread-safe file store backed by process memory, a folder on disk
// or Redis.
type Store struct {
	mu     sync.RWMutex
	files  map[string]*StoredFile
	redis  *redisBackend
	dir    *statedir.Dir
	limits SharedLimits
	// refused holds what RefuseOrg says when only memory keeps the files.
	refused statedir.Refused
}

// NewStore creates a new in-memory file store.
func NewStore() *Store {
	return &Store{
		files:   make(map[string]*StoredFile),
		refused: make(statedir.Refused),
	}
}

// NewRedisStore creates a Redis-backed file store shared across replicas.
func NewRedisStore(client *redisstate.Client, prefix string) *Store {
	return NewRedisStoreWithTTL(client, prefix, DefaultFileTTL)
}

// NewRedisStoreWithTTL creates a Redis-backed file store with an explicit TTL.
func NewRedisStoreWithTTL(client *redisstate.Client, prefix string, ttl time.Duration) *Store {
	return NewRedisStoreWithLimits(client, prefix, ttl, DefaultSharedLimits)
}

// NewRedisStoreWithLimits creates a Redis-backed file store with an explicit
// TTL and size limits. A zero limit is not enforced.
func NewRedisStoreWithLimits(client *redisstate.Client, prefix string, ttl time.Duration, limits SharedLimits) *Store {
	if ttl <= 0 {
		ttl = DefaultFileTTL
	}
	return &Store{
		files:  make(map[string]*StoredFile),
		redis:  newRedisBackend(client, prefix, ttl),
		limits: limits,
	}
}

// Shared reports whether the store is backed by Redis rather than local memory.
func (s *Store) Shared() bool {
	return s.redis != nil
}

// Limits returns the size limits the store enforces; an in-memory store has
// none (zero values).
func (s *Store) Limits() SharedLimits {
	return s.limits
}

// Upload stores a file and returns its metadata.
func (s *Store) Upload(orgID, filename, purpose string, content []byte) *models.FileObject {
	meta, _ := s.UploadErr(orgID, filename, purpose, content)
	return meta
}

// UploadErr stores a file and returns its metadata or a *StoreError on backend
// failure. A store with limits returns ErrFileTooLarge, ErrOrgStorageFull,
// ErrTooManyFiles or ErrStorageFull, and stores nothing, when the file is over
// them.
func (s *Store) UploadErr(orgID, filename, purpose string, content []byte) (*models.FileObject, error) {
	if s.redis != nil {
		if s.limits.MaxFileBytes > 0 && int64(len(content)) > s.limits.MaxFileBytes {
			return nil, ErrFileTooLarge
		}
		if len(filename)+len(purpose) > maxSharedMetadataBytes {
			return nil, ErrFileTooLarge
		}
	}
	id := generateFileID()
	data := content
	if s.dir == nil {
		data = bytes.Clone(content)
	}
	now := time.Now()

	meta := models.FileObject{
		ID:        id,
		Object:    "file",
		Bytes:     len(data),
		CreatedAt: now.Unix(),
		Filename:  filename,
		Purpose:   purpose,
		Status:    "uploaded",
	}
	if s.redis != nil && s.redis.ttl > 0 {
		exp := now.Add(s.redis.ttl).Unix()
		meta.ExpiresAt = &exp
	}

	stored := &StoredFile{
		Meta:    meta,
		OrgID:   orgID,
		Content: data,
	}

	if s.redis != nil {
		if err := s.redis.upload(stored, s.limits.MaxOrgBytes); err != nil {
			return nil, err
		}
		return &meta, nil
	}
	if s.dir != nil {
		if err := s.uploadToDir(stored); err != nil {
			return nil, err
		}
		return &meta, nil
	}

	s.mu.Lock()
	defer s.mu.Unlock()
	if s.refused.Has(orgID) {
		return nil, fmt.Errorf("file store upload: %w", statedir.ErrOwnerRemoved)
	}
	s.files[id] = stored
	return &meta, nil
}

// newFileID returns "file-" and 96 random bits in hex, as async job ids are.
// An id carries nothing about other uploads: a process-wide counter told any
// org how many files every org had uploaded before it, and made other orgs'
// ids guessable.
func newFileID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "file-" + hex.EncodeToString(b)
}

// Get retrieves a file by ID. It returns nil unless the file belongs to orgID
// exactly: "" is the no-org tenant, not a wildcard.
func (s *Store) Get(id, orgID string) *StoredFile {
	f, _ := s.GetErr(id, orgID)
	return f
}

// GetErr retrieves a file by ID with org isolation, returning a *StoreError on
// backend failure. It reads the whole file: see MetaErr and OpenErr.
func (s *Store) GetErr(id, orgID string) (*StoredFile, error) {
	if s.redis != nil {
		return s.redis.get(id, orgID)
	}
	f := s.inMemory(id, orgID)
	if f == nil || s.dir == nil {
		return f, nil
	}
	open, err := s.openFromDir(f)
	if open == nil || err != nil {
		return nil, err
	}
	defer open.Content.Close()
	content, err := io.ReadAll(open.Content)
	if err != nil {
		return nil, fmt.Errorf("file store get: %w", err)
	}
	return &StoredFile{Meta: f.Meta, OrgID: f.OrgID, Content: content}, nil
}

// inMemory is what memory holds of a file that belongs to orgID exactly: all of
// it, or without the content when that is in a folder.
func (s *Store) inMemory(id, orgID string) *StoredFile {
	s.mu.RLock()
	defer s.mu.RUnlock()
	if f := s.files[id]; f != nil && f.OrgID == orgID {
		return f
	}
	return nil
}

// MetaErr is GetErr for a file's details. Only Redis is asked for them.
func (s *Store) MetaErr(id, orgID string) (*models.FileObject, error) {
	var f *StoredFile
	if s.redis == nil {
		f = s.inMemory(id, orgID)
	} else {
		var err error
		if f, err = s.redis.get(id, orgID); err != nil {
			return nil, err
		}
	}
	if f == nil {
		return nil, nil
	}
	meta := f.Meta
	return &meta, nil
}

// OpenErr is GetErr for a file that is sent on: one in a folder is read as the
// caller reads it.
func (s *Store) OpenErr(id, orgID string) (*OpenFile, error) {
	if s.dir != nil {
		if f := s.inMemory(id, orgID); f != nil {
			return s.openFromDir(f)
		}
		return nil, nil
	}
	f, err := s.GetErr(id, orgID)
	if f == nil || err != nil {
		return nil, err
	}
	return &OpenFile{Meta: f.Meta, Size: int64(len(f.Content)), Content: io.NopCloser(bytes.NewReader(f.Content))}, nil
}

// List returns the files that belong to orgID exactly ("" lists only no-org
// files, not every org's).
func (s *Store) List(orgID, purpose string) []models.FileObject {
	res, _ := s.ListErr(orgID, purpose)
	return res
}

// ListErr returns all files for an org, or a *StoreError on backend failure.
func (s *Store) ListErr(orgID, purpose string) ([]models.FileObject, error) {
	if s.redis != nil {
		return s.redis.list(orgID, purpose)
	}

	s.mu.RLock()
	defer s.mu.RUnlock()

	var result []models.FileObject
	for _, f := range s.files {
		// Filter by org.
		if f.OrgID != orgID {
			continue
		}
		// Filter by purpose if specified.
		if purpose != "" && f.Meta.Purpose != purpose {
			continue
		}
		result = append(result, f.Meta)
	}
	return result, nil
}

// Delete removes a file that belongs to orgID exactly. Returns true if deleted.
func (s *Store) Delete(id, orgID string) bool {
	ok, _ := s.DeleteErr(id, orgID)
	return ok
}

// DeleteErr removes a file with org isolation, returning a *StoreError on backend failure.
func (s *Store) DeleteErr(id, orgID string) (bool, error) {
	if s.redis != nil {
		return s.redis.delete(id, orgID)
	}

	f := s.inMemory(id, orgID)
	if f == nil {
		return false, nil
	}
	if s.dir != nil {
		if err := s.dir.Delete(statedir.Name(id)); err != nil {
			return false, fmt.Errorf("file store delete: %w", err)
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.files[id] == nil {
		return false, nil // another call deleted it meanwhile
	}
	delete(s.files, id)
	return true, nil
}

// RefuseOrg makes the store take no new file of orgID for an hour, or take them
// again. In Redis this holds for every replica.
func (s *Store) RefuseOrg(orgID string, refuse bool) error {
	switch {
	case s.redis != nil:
		return s.redis.refuse(orgID, refuse)
	case s.dir != nil:
		s.dir.RefuseOwner(orgID, refuse)
	default:
		s.mu.Lock()
		defer s.mu.Unlock()
		s.refused.Set(orgID, refuse)
	}
	return nil
}

// RemoveOrg removes every file of orgID. others is the number of damaged records
// in the folder that do not say whose they are. After an error the files that
// could not be removed are still listed, and the call can be repeated.
func (s *Store) RemoveOrg(orgID string) (removed, others int, err error) {
	if s.redis != nil {
		files, err := s.redis.list(orgID, "")
		for _, f := range files {
			ok, deleteErr := s.redis.delete(f.ID, orgID)
			if deleteErr != nil {
				return removed, 0, deleteErr
			}
			if ok {
				removed++
			}
		}
		return removed, 0, err
	}
	if s.dir != nil {
		if removed, others, err = s.dir.RemoveOwner(orgID); err != nil {
			err = fmt.Errorf("file store remove: %w", err)
		}
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for id, f := range s.files {
		if f.OrgID != orgID || s.dir != nil && s.dir.Size(statedir.Name(id)) > 0 {
			continue
		}
		delete(s.files, id)
		if s.dir == nil {
			removed++
		}
	}
	return removed, others, err
}

// Count returns the number of files in the store.
func (s *Store) Count() int {
	if s.redis != nil {
		n, _ := s.redis.count()
		return n
	}

	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.files)
}

func generateFileID() string {
	b := make([]byte, 12)
	if _, err := rand.Read(b); err != nil {
		panic("crypto/rand.Read failed: " + err.Error())
	}
	return "file-" + hex.EncodeToString(b)
}
