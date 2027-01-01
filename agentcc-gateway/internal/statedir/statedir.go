// Package statedir keeps what the gateway has accepted in a folder on disk, so
// that a restart loses none of it on an install without Redis.
package statedir

import (
	"bufio"
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	recordSuffix = ".rec"
	batchSuffix  = ".batch" // the files of the batches, which are no records of a Dir
	tempPrefix   = ".tmp-"
	// unreadableDir is where a Dir puts the records it cannot read.
	unreadableDir = "unreadable"
	// BlockBytes is the smallest space a file takes on the usual file systems.
	BlockBytes = 4 << 10
	// maxHeaderBytes bounds the header line that Load reads into memory.
	maxHeaderBytes = 16 << 20
	// RefuseFor is how long a refusal lasts: longer than the gateway
	// goes on accepting a key that was deleted.
	RefuseFor = time.Hour
	// loadReaders is how many records Load reads at a time. Most of that time is
	// waiting for the disk.
	loadReaders = 8
)

var (
	// ErrInUse is returned by Open while another gateway uses the folder.
	ErrInUse = errors.New("another gateway uses the state folder")
	// ErrFull is returned when a record would put its Dir over its size limit.
	// The record it was to replace stays, as with the next three.
	ErrFull = errors.New("the state folder is full")
	// ErrOwnerFull is returned when a record would put its owner over the size
	// that LimitOwners set.
	ErrOwnerFull = errors.New("the owner's share of the state folder is full")
	// ErrOwnerRecords is returned when a record would put its owner over the
	// number of records that LimitOwners set.
	ErrOwnerRecords = errors.New("the owner has too many records in the state folder")
	// ErrDiskFull is returned when the disk itself has no room, whatever the
	// limits say.
	ErrDiskFull = errors.New("the disk of the state folder is full")

	// ErrDamaged is returned for a record that lost its end or its first line.
	ErrDamaged = errors.New("the record is cut off or damaged")

	// ErrOwnerRemoved is returned for a record of an owner that RefuseOwner
	// names.
	ErrOwnerRemoved = errors.New("the owner was removed from the state folder")
)

// Root is the folder one running gateway keeps its state in.
type Root struct {
	path     string
	maxBytes int64

	mu    sync.Mutex
	lock  *os.File
	holds int
}

// Open creates the folder if it must, and locks it: two gateways never share
// one. The lock ends with Close, or with the process, also when it is killed.
func Open(path string, maxBytes int64) (*Root, error) {
	if err := os.MkdirAll(path, 0o700); err != nil {
		return nil, fmt.Errorf("create the state folder: %w", err)
	}
	lock, err := os.OpenFile(filepath.Join(path, "lock"), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, fmt.Errorf("lock the state folder: %w", err)
	}
	if err := lockFile(lock); err != nil {
		lock.Close()
		return nil, fmt.Errorf("lock the state folder %s: %w", path, err)
	}
	return &Root{path: path, maxBytes: maxBytes, lock: lock, holds: 1}, nil
}

// Path is where the state folder is, or empty when r is nil.
func (r *Root) Path() string {
	if r == nil {
		return ""
	}
	return r.path
}

// Hold keeps the folder locked until one more Close: for a second part of the
// gateway that writes to it until its own end.
func (r *Root) Hold() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.holds++
}

// Close gives up the hold of Open or of one Hold. The last one releases the
// folder for another gateway.
func (r *Root) Close() error {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.holds == 0 {
		return nil
	}
	if r.holds--; r.holds > 0 {
		return nil
	}
	return r.lock.Close()
}

// Share is a subfolder for state that is not kept as records.
type Share struct {
	Path string
	// MaxBytes is the most the subfolder may take. Its user sees to it.
	MaxBytes int64

	root *Root // the folder stays locked while a Share is in use, see Dir
}

// Share is the subfolder name, which may take percent of the folder's limit.
func (r *Root) Share(name string, percent int64) Share {
	return Share{Path: filepath.Join(r.path, name), MaxBytes: r.maxBytes * percent / 100, root: r}
}

// Secret is a random key that stays the same for as long as the folder does.
// The first call makes it.
func (r *Root) Secret(name string) ([]byte, error) {
	d := &Dir{path: r.path}
	path := filepath.Join(r.path, name)
	key, err := os.ReadFile(path)
	if err == nil && len(key) == sha256.Size {
		return key, nil
	}
	if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	key = make([]byte, sha256.Size)
	if _, err := rand.Read(key); err != nil {
		return nil, err
	}
	temp, err := d.writeTemp(key)
	if err == nil {
		err = os.Rename(temp, path)
	}
	if err != nil {
		if temp != "" {
			_ = os.Remove(temp)
		}
		return nil, err
	}
	return key, d.Sync()
}

// Dir opens the subfolder name, which may take percent of the folder's limit.
func (r *Root) Dir(name string, percent int64) (*Dir, error) {
	share := r.Share(name, percent)
	d := &Dir{
		root:     r,
		path:     share.Path,
		maxBytes: share.MaxBytes,
		records:  make(map[string]record),
		owners:   make(map[string]usage),
		removed:  make(Refused),
	}
	if err := os.MkdirAll(d.path, 0o700); err != nil {
		return nil, fmt.Errorf("create the state folder %s: %w", name, err)
	}
	entries, err := os.ReadDir(d.path)
	if err != nil {
		return nil, fmt.Errorf("read the state folder %s: %w", name, err)
	}
	for _, e := range entries {
		if strings.HasPrefix(e.Name(), tempPrefix) {
			// A write that the last process did not finish.
			_ = os.Remove(filepath.Join(d.path, e.Name()))
			continue
		}
		id, ok := strings.CutSuffix(e.Name(), recordSuffix)
		if !ok {
			continue
		}
		info, err := e.Info()
		if err != nil {
			return nil, fmt.Errorf("read the state folder %s: %w", name, err)
		}
		size := SizeOnDisk(info.Size())
		d.records[id] = record{size: size}
		d.used += size
	}
	return d, nil
}

// Dir holds records of one kind: each a header line and a body, under a name
// that Name made. Every size it counts is the space on the disk, header
// included, in whole blocks.
type Dir struct {
	// root is here so that the folder stays locked for as long as a Dir can
	// write to it: a Root that nothing refers to loses its lock.
	root     *Root
	path     string
	maxBytes int64

	mu              sync.Mutex
	records         map[string]record
	used            int64
	owners          map[string]usage
	maxOwnerBytes   int64
	maxOwnerRecords int
	removed         Refused // owners that RefuseOwner names
}

// record is what a Dir knows of one of its files.
type record struct {
	size int64
	// owned is false from Dir until Load, which finds the owner.
	owned bool
	owner string
}

// usage is what the records of one owner take together.
type usage struct {
	bytes   int64
	records int
}

// Name makes a record name of ids that callers and providers choose: none of
// them ever becomes part of a path.
func Name(ids ...string) string {
	h := sha256.New()
	for _, id := range ids {
		fmt.Fprintf(h, "%d:%s", len(id), id)
	}
	return hex.EncodeToString(h.Sum(nil))
}

// RecordSize is the space that a record takes.
func RecordSize(header, body []byte) int64 {
	length := strconv.Itoa(len(body))
	return SizeOnDisk(int64(len(length) + len(" ") + len(header) + len("\n") + len(body)))
}

// SizeOnDisk is the space that a file with size bytes takes.
func SizeOnDisk(size int64) int64 {
	return (size + BlockBytes - 1) / BlockBytes * BlockBytes
}

// Path is where the folder is.
func (d *Dir) Path() string {
	return d.path
}

// MaxBytes is the most the records may take together.
func (d *Dir) MaxBytes() int64 {
	return d.maxBytes
}

// Size is the space that a record takes, 0 when there is none.
func (d *Dir) Size(name string) int64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.records[name].size
}

// LimitOwners bounds what the records of one owner may take. Records that are
// there already count, but none is removed. A limit of 0 is none.
func (d *Dir) LimitOwners(maxBytes int64, maxRecords int) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.maxOwnerBytes, d.maxOwnerRecords = maxBytes, maxRecords
}

// Put stores a record that has no owner; see PutFor.
func (d *Dir) Put(name string, header, body []byte) error {
	return d.PutFor("", name, header, body)
}

// PutFor stores a record of owner, in place of the one that had the name. The
// header must be one line, as json.Marshal writes it. When PutFor returns nil,
// the record is on the disk and survives a kill and a power cut.
func (d *Dir) PutFor(owner, name string, header, body []byte) error {
	// The first line starts with the size of the body, which tells a whole
	// record from one that lost its end.
	line := make([]byte, 0, len(header)+24)
	line = strconv.AppendInt(line, int64(len(body)), 10)
	line = append(line, ' ')
	line = append(line, header...)
	line = append(line, '\n')

	added := record{size: RecordSize(header, body), owned: true, owner: owner}
	if err := d.reserve(name, added); err != nil {
		return err
	}
	temp, err := d.writeTemp(line, body)

	d.mu.Lock()
	if err == nil && d.removed.Has(owner) {
		err = ErrOwnerRemoved
	}
	if err == nil {
		err = os.Rename(temp, d.file(name))
	}
	if err != nil {
		d.count(added, -1)
		d.mu.Unlock()
		if temp != "" {
			_ = os.Remove(temp)
		}
		if noSpaceLeft(err) {
			return fmt.Errorf("%w: %w", ErrDiskFull, err)
		}
		return err
	}
	if old, ok := d.records[name]; ok {
		d.count(old, -1)
	}
	d.records[name] = added
	d.mu.Unlock()
	return d.Sync()
}

// reserve counts a record that is about to be written, unless it is over a
// limit once the one it replaces is gone.
func (d *Dir) reserve(name string, added record) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	old, replaces := d.records[name]
	owner := d.owners[added.owner]
	if replaces && old.owned && old.owner == added.owner {
		owner.bytes -= old.size
		owner.records--
	}
	switch {
	case d.removed.Has(added.owner):
		return ErrOwnerRemoved
	case d.maxOwnerRecords > 0 && owner.records >= d.maxOwnerRecords:
		return ErrOwnerRecords
	case d.maxOwnerBytes > 0 && owner.bytes+added.size > d.maxOwnerBytes:
		return ErrOwnerFull
	case d.used-old.size+added.size > d.maxBytes:
		return ErrFull
	}
	d.count(added, 1)
	return nil
}

// count adds r to the sums, or takes it out with -1. The caller holds mu.
func (d *Dir) count(r record, sign int) {
	d.used += int64(sign) * r.size
	if !r.owned {
		return
	}
	u := d.owners[r.owner]
	u.bytes += int64(sign) * r.size
	u.records += sign
	if u == (usage{}) {
		delete(d.owners, r.owner)
		return
	}
	d.owners[r.owner] = u
}

func (d *Dir) writeTemp(parts ...[]byte) (path string, err error) {
	f, err := os.CreateTemp(d.path, tempPrefix+"*")
	if err != nil {
		return "", err
	}
	defer func() {
		if closeErr := f.Close(); err == nil {
			err = closeErr
		}
	}()
	for _, part := range parts {
		if _, err := f.Write(part); err != nil {
			return f.Name(), err
		}
	}
	return f.Name(), f.Sync()
}

// Sync makes the folder's own entries survive a power cut.
func (d *Dir) Sync() error {
	f, err := os.Open(d.path)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

// Body is the body of a record that is read from the disk piece by piece. A
// record that is deleted meanwhile can still be read to its end.
type Body struct {
	io.Reader
	Size int64
	file *os.File
}

// Close ends the reading.
func (b *Body) Close() error {
	return b.file.Close()
}

// Open gives a record to read. The error is fs.ErrNotExist when there is none.
// A record that lost its end is an error too, before any of it is read.
func (d *Dir) Open(name string) (header []byte, body *Body, err error) {
	f, err := os.Open(d.file(name))
	if err != nil {
		return nil, nil, err
	}
	defer func() {
		if err != nil {
			f.Close()
		}
	}()
	line, err := bufio.NewReader(io.LimitReader(f, maxHeaderBytes)).ReadBytes('\n')
	if errors.Is(err, io.EOF) {
		return nil, nil, damaged(name)
	}
	if err != nil {
		return nil, nil, err
	}
	length, header, _ := bytes.Cut(line[:len(line)-1], []byte{' '})
	size, err := strconv.ParseInt(string(length), 10, 64)
	if err != nil || size < 0 {
		return nil, nil, damaged(name)
	}
	info, err := f.Stat()
	if err != nil {
		return nil, nil, err
	}
	if info.Size() != int64(len(line))+size {
		return nil, nil, damaged(name)
	}
	if _, err := f.Seek(int64(len(line)), io.SeekStart); err != nil {
		return nil, nil, err
	}
	return header, &Body{Reader: io.LimitReader(f, size), Size: size, file: f}, nil
}

// damaged names the record's file, so that an operator can find it.
func damaged(name string) error {
	return fmt.Errorf("%w: %s", ErrDamaged, name+recordSuffix)
}

// Get reads a whole record into memory; see Open.
func (d *Dir) Get(name string) (header, body []byte, err error) {
	header, r, err := d.Open(name)
	if err != nil {
		return nil, nil, err
	}
	defer r.Close()
	body = make([]byte, r.Size)
	if _, err := io.ReadFull(r, body); err != nil {
		return nil, nil, err
	}
	return header, body, nil
}

// Delete removes a record; one that does not exist is no error.
func (d *Dir) Delete(name string) error {
	if err := d.Remove(name); err != nil {
		return err
	}
	return d.Sync()
}

// Remove is Delete without the wait for the disk. Call Sync after the last of
// several.
func (d *Dir) Remove(name string) error {
	d.mu.Lock()
	defer d.mu.Unlock()
	if err := os.Remove(d.file(name)); err != nil && !errors.Is(err, os.ErrNotExist) {
		return err
	}
	d.forget(name)
	return nil
}

// forget takes a record that left the folder out of the sums. The caller holds
// mu.
func (d *Dir) forget(name string) {
	if r, ok := d.records[name]; ok {
		d.count(r, -1)
		delete(d.records, name)
	}
}

// RefuseOwner makes the Dir take no new record of owner for an hour, or take
// them again. Call it before RemoveOwner: a write that is under way then leaves
// nothing behind.
func (d *Dir) RefuseOwner(owner string, refuse bool) {
	d.mu.Lock()
	defer d.mu.Unlock()
	d.removed.Set(owner, refuse)
}

// RemoveOwner removes every record of owner, also those that Load set aside.
// others counts the damaged ones that do not say whose they are. A record that
// Load could not read is read again: when that fails, it may be owner's, and
// nothing is removed. After an error the call can be repeated.
func (d *Dir) RemoveOwner(owner string) (removed, others int, err error) {
	var names, unread []string
	d.mu.Lock()
	for name, r := range d.records {
		switch {
		case !r.owned:
			unread = append(unread, name)
		case r.owner == owner:
			names = append(names, name)
		}
	}
	d.mu.Unlock()
	for _, name := range unread {
		line, readErr := firstLine(d.file(name))
		if errors.Is(readErr, os.ErrNotExist) {
			continue
		}
		if readErr != nil {
			return 0, 0, unknownOwner(readErr)
		}
		switch is, known := ownerIn(line, owner); {
		case is:
			names = append(names, name)
		case !known:
			others++
		}
	}
	for _, name := range names {
		if removeErr := d.Remove(name); removeErr != nil {
			err = removeErr
			continue
		}
		removed++
	}
	aside, asideOthers, asideErr := d.removeSetAside(owner)
	return removed + aside, others + asideOthers, errors.Join(err, asideErr, d.Sync())
}

// Refused names owners that a store takes no new records of, each for
// RefuseFor. The store's lock guards it.
type Refused map[string]time.Time

// Set starts or ends the refusal of owner.
func (r Refused) Set(owner string, refuse bool) {
	if refuse {
		r[owner] = time.Now()
	} else {
		delete(r, owner)
	}
}

// Has reports whether owner is refused now.
func (r Refused) Has(owner string) bool {
	at, ok := r[owner]
	if ok && time.Since(at) > RefuseFor {
		delete(r, owner)
		return false
	}
	return ok
}

func (d *Dir) removeSetAside(owner string) (removed, others int, err error) {
	folder := filepath.Join(d.path, unreadableDir)
	entries, err := os.ReadDir(folder)
	if errors.Is(err, os.ErrNotExist) {
		return 0, 0, nil
	}
	if err != nil {
		return 0, 0, err
	}
	for _, e := range entries {
		path := filepath.Join(folder, e.Name())
		line, readErr := firstLine(path)
		if errors.Is(readErr, os.ErrNotExist) {
			continue
		}
		if readErr != nil {
			err = unknownOwner(readErr)
			continue
		}
		is, known := ownerIn(line, owner)
		if !is {
			if !known {
				others++
			}
			continue
		}
		if removeErr := os.Remove(path); removeErr != nil {
			err = removeErr
			continue
		}
		removed++
	}
	return removed, others, err
}

// unknownOwner is the error of a record that the disk does not give: it can be
// anybody's.
func unknownOwner(err error) error {
	return fmt.Errorf("a record cannot be read, so its organization is unknown: %w", err)
}

// RecordsOf counts owner's records in the state folder at path, and the damaged
// ones that do not say whose they are. Among them are writes that a kill cut off:
// they stay until a gateway opens the folder. It is for a folder that this gateway
// does not use: it only reads, and does not ask for the lock. kinds are the names
// of its Dirs. A folder that does not exist holds none.
func RecordsOf(path, owner string, kinds ...string) (records, others int, err error) {
	for _, kind := range kinds {
		for _, folder := range []string{filepath.Join(path, kind), filepath.Join(path, kind, unreadableDir)} {
			entries, dirErr := os.ReadDir(folder)
			if errors.Is(dirErr, os.ErrNotExist) {
				continue
			}
			if dirErr != nil {
				return records, others, dirErr
			}
			var names []string
			for _, e := range entries {
				if strings.HasSuffix(e.Name(), recordSuffix) || strings.HasSuffix(e.Name(), batchSuffix) || strings.HasPrefix(e.Name(), tempPrefix) {
					names = append(names, e.Name())
				}
			}
			for r := range readAll(names, func(name string) ([]byte, error) { return firstLine(filepath.Join(folder, name)) }) {
				switch is, known := ownerIn(r.header, owner); {
				case errors.Is(r.err, os.ErrNotExist): // removed meanwhile
				case r.err != nil:
					err = unknownOwner(r.err)
				case is:
					records++
				case !known:
					others++
				}
			}
		}
	}
	return records, others, err
}

// ownerField is how every header line that has an owner names it.
const ownerField = `"org_id":"`

// ownerIn reports whether a record's first line says that it is owner's, and
// whether it says whose it is at all.
func ownerIn(line []byte, owner string) (is, known bool) {
	_, rest, _ := bytes.Cut(line, []byte(ownerField))
	value, _, known := bytes.Cut(rest, []byte{'"'})
	// The headers are JSON too, so the owner is written there as it is here.
	want, err := json.Marshal(owner)
	return known && err == nil && bytes.Equal(value, want[1:len(want)-1]), known
}

// IsOf reads whose the file at path is (ownerIn).
func IsOf(path, owner string) (is, known bool, err error) {
	line, err := firstLine(path)
	if err != nil {
		return false, false, unknownOwner(err)
	}
	is, known = ownerIn(line, owner)
	return is, known, nil
}

// firstLine returns the start of a file up to its first line break.
func firstLine(path string) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	line, err := bufio.NewReader(io.LimitReader(f, maxHeaderBytes)).ReadBytes('\n')
	if err != nil && !errors.Is(err, io.EOF) {
		return nil, err
	}
	return line, nil
}

// Load calls read with every record's header and counts the record for the
// owner it returns. A damaged record, or one that read returns an error for,
// is moved to a subfolder: it is never given out and takes no share. A record
// that the disk does not give now stays, and keeps its share.
func (d *Dir) Load(read func(name string, header []byte) (owner string, err error)) {
	d.mu.Lock()
	names := make([]string, 0, len(d.records))
	for name := range d.records {
		names = append(names, name)
	}
	d.mu.Unlock()

	aside, failed := 0, 0
	var asideErr, failedErr error
	for r := range readAll(names, func(name string) ([]byte, error) {
		header, body, err := d.Open(name)
		if err == nil {
			body.Close()
		}
		return header, err
	}) {
		owner, err := "", r.err
		if err == nil {
			owner, err = read(r.name, r.header)
		} else if !errors.Is(err, ErrDamaged) {
			failed, failedErr = failed+1, err
			continue
		}
		if err == nil {
			d.setOwner(r.name, owner)
			continue
		}
		if moveErr := d.setAside(r.name); moveErr != nil {
			failed, failedErr = failed+1, moveErr
			continue
		}
		aside, asideErr = aside+1, err
	}
	if aside > 0 {
		if err := d.Sync(); err != nil {
			failedErr = err
		}
		slog.Error("records of the state folder cannot be read and were set aside",
			"records", aside, "folder", filepath.Join(d.path, unreadableDir), "last_error", asideErr)
	}
	if failedErr != nil {
		slog.Error("records of the state folder cannot be read now", "folder", d.path, "records", failed, "last_error", failedErr)
	}
}

// readRecord is what a reader of readAll found.
type readRecord struct {
	name   string
	header []byte
	err    error
}

// readAll calls read for each name, several at a time, and gives the results in
// any order. The caller must read the channel to its end.
func readAll(names []string, read func(name string) ([]byte, error)) <-chan readRecord {
	next, results := make(chan string), make(chan readRecord)
	var readers sync.WaitGroup
	for range min(loadReaders, len(names)) {
		readers.Go(func() {
			for name := range next {
				header, err := read(name)
				results <- readRecord{name, header, err}
			}
		})
	}
	go func() {
		for _, name := range names {
			next <- name
		}
		close(next)
		readers.Wait()
		close(results)
	}()
	return results
}

func (d *Dir) setOwner(name, owner string) {
	d.mu.Lock()
	defer d.mu.Unlock()
	r, ok := d.records[name]
	if !ok || r.owned {
		return
	}
	d.count(r, -1)
	r.owned, r.owner = true, owner
	d.count(r, 1)
	d.records[name] = r
}

func (d *Dir) setAside(name string) error {
	folder := filepath.Join(d.path, unreadableDir)
	if err := os.MkdirAll(folder, 0o700); err != nil {
		return err
	}
	d.mu.Lock()
	defer d.mu.Unlock()
	if err := os.Rename(d.file(name), filepath.Join(folder, name+recordSuffix)); err != nil {
		return err
	}
	d.forget(name)
	return nil
}

// RemoveSetAside removes the records that Load has set aside and that were
// written before t. It leaves whatever else is in that subfolder, and one that
// cannot be removed holds back no other.
func (d *Dir) RemoveSetAside(t time.Time) error {
	folder := filepath.Join(d.path, unreadableDir)
	entries, err := os.ReadDir(folder)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	removed := 0
	var failed error
	for _, e := range entries {
		if !strings.HasSuffix(e.Name(), recordSuffix) {
			continue
		}
		info, err := e.Info()
		if err != nil || !info.ModTime().Before(t) {
			continue
		}
		if err := os.Remove(filepath.Join(folder, e.Name())); err == nil {
			removed++
		} else if !errors.Is(err, os.ErrNotExist) {
			failed = err
		}
	}
	if removed > 0 {
		slog.Info("damaged records were removed from the state folder", "records", removed, "folder", folder)
	}
	return failed
}

func (d *Dir) file(name string) string {
	return filepath.Join(d.path, name+recordSuffix)
}
