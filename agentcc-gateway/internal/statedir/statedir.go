// Package statedir keeps what the gateway has accepted in a folder on disk, so
// that a restart loses none of it on an install without Redis.
package statedir

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
)

const (
	recordSuffix = ".rec"
	tempPrefix   = ".tmp-"
	// blockBytes is the smallest space a file takes on the usual file systems.
	blockBytes = 4 << 10
	// maxHeaderBytes bounds the header line that Load reads into memory.
	maxHeaderBytes = 16 << 20
)

// ErrFull is returned when a record would put its Dir over its size limit. The
// record it was to replace stays.
var ErrFull = errors.New("the state folder is full")

// Root is the folder one running gateway keeps its state in.
type Root struct {
	path     string
	maxBytes int64
	lock     *os.File
}

// Open creates the folder if it must, and locks it: two gateways never share
// one. The lock ends with the process, also when it is killed.
func Open(path string, maxBytes int64) (*Root, error) {
	if err := os.MkdirAll(path, 0o700); err != nil {
		return nil, fmt.Errorf("create the state folder: %w", err)
	}
	lock, err := os.OpenFile(filepath.Join(path, "lock"), os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, fmt.Errorf("lock the state folder: %w", err)
	}
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		lock.Close()
		return nil, fmt.Errorf("another gateway uses the state folder %s: %w", path, err)
	}
	return &Root{path: path, maxBytes: maxBytes, lock: lock}, nil
}

// Close releases the folder for another gateway.
func (r *Root) Close() error {
	return r.lock.Close()
}

// Share is the subfolder name for state that is not kept as records, and the
// most it may take: percent of the folder's limit.
func (r *Root) Share(name string, percent int64) (path string, maxBytes int64) {
	return filepath.Join(r.path, name), r.maxBytes * percent / 100
}

// Dir opens the subfolder name, which may take percent of the folder's limit.
func (r *Root) Dir(name string, percent int64) (*Dir, error) {
	path, maxBytes := r.Share(name, percent)
	d := &Dir{
		path:     path,
		maxBytes: maxBytes,
		sizes:    make(map[string]int64),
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
		record, ok := strings.CutSuffix(e.Name(), recordSuffix)
		if !ok {
			continue
		}
		info, err := e.Info()
		if err != nil {
			return nil, fmt.Errorf("read the state folder %s: %w", name, err)
		}
		d.sizes[record] = SizeOnDisk(info.Size())
		d.used += SizeOnDisk(info.Size())
	}
	return d, nil
}

// Dir holds records of one kind: each a header line and a body, under a name
// that Name made.
type Dir struct {
	path     string
	maxBytes int64

	mu    sync.Mutex
	sizes map[string]int64
	used  int64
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

// MaxBytes is the most the records may take together.
func (d *Dir) MaxBytes() int64 {
	return d.maxBytes
}

// Size is the space that a record takes, 0 when there is none.
func (d *Dir) Size(name string) int64 {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.sizes[name]
}

// Put stores a record, in place of the one that had the name. The header must
// be one line, as json.Marshal writes it. When Put returns nil, the record is
// on the disk and survives a kill and a power cut.
func (d *Dir) Put(name string, header, body []byte) error {
	size := SizeOnDisk(int64(len(header) + 1 + len(body)))
	d.mu.Lock()
	if d.used-d.sizes[name]+size > d.maxBytes {
		d.mu.Unlock()
		return ErrFull
	}
	d.used += size
	d.mu.Unlock()

	temp, err := d.writeTemp(header, body)

	d.mu.Lock()
	if err == nil {
		err = os.Rename(temp, d.file(name))
	}
	if err != nil {
		d.used -= size
		d.mu.Unlock()
		if temp != "" {
			_ = os.Remove(temp)
		}
		return err
	}
	d.used -= d.sizes[name]
	d.sizes[name] = size
	d.mu.Unlock()
	return d.sync()
}

func (d *Dir) writeTemp(header, body []byte) (path string, err error) {
	f, err := os.CreateTemp(d.path, tempPrefix+"*")
	if err != nil {
		return "", err
	}
	defer func() {
		if closeErr := f.Close(); err == nil {
			err = closeErr
		}
	}()
	for _, part := range [][]byte{header, {'\n'}, body} {
		if _, err := f.Write(part); err != nil {
			return f.Name(), err
		}
	}
	return f.Name(), f.Sync()
}

// sync makes the folder's own entries survive a power cut.
func (d *Dir) sync() error {
	f, err := os.Open(d.path)
	if err != nil {
		return err
	}
	defer f.Close()
	return f.Sync()
}

// Get reads a record. The error is fs.ErrNotExist when there is none.
func (d *Dir) Get(name string) (header, body []byte, err error) {
	data, err := os.ReadFile(d.file(name))
	if err != nil {
		return nil, nil, err
	}
	header, body, ok := bytes.Cut(data, []byte{'\n'})
	if !ok {
		return nil, nil, io.ErrUnexpectedEOF
	}
	return header, body, nil
}

// Delete removes a record; one that does not exist is no error.
func (d *Dir) Delete(name string) error {
	d.mu.Lock()
	err := os.Remove(d.file(name))
	if err == nil || errors.Is(err, os.ErrNotExist) {
		d.used -= d.sizes[name]
		delete(d.sizes, name)
	}
	d.mu.Unlock()
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	return d.sync()
}

// Load calls keep with every record's header and removes the records it
// refuses. A record that cannot be read now stays as it is.
func (d *Dir) Load(keep func(name string, header []byte) bool) {
	d.mu.Lock()
	names := make([]string, 0, len(d.sizes))
	for name := range d.sizes {
		names = append(names, name)
	}
	d.mu.Unlock()
	for _, name := range names {
		header, err := d.header(name)
		if err == nil && !keep(name, header) {
			err = d.Delete(name)
		}
		if err != nil {
			slog.Warn("a record of the state folder is skipped", "kind", filepath.Base(d.path), "error", err)
		}
	}
}

func (d *Dir) header(name string) ([]byte, error) {
	f, err := os.Open(d.file(name))
	if err != nil {
		return nil, err
	}
	defer f.Close()
	line, err := bufio.NewReader(io.LimitReader(f, maxHeaderBytes)).ReadBytes('\n')
	if err != nil {
		return nil, err
	}
	return line[:len(line)-1], nil
}

func (d *Dir) file(name string) string {
	return filepath.Join(d.path, name+recordSuffix)
}

// SizeOnDisk is the space that a file of size bytes takes.
func SizeOnDisk(size int64) int64 {
	return (size + blockBytes - 1) / blockBytes * blockBytes
}
