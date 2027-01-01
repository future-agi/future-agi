package statedir

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

func open(t *testing.T, path string, maxBytes int64) *Root {
	t.Helper()
	root, err := Open(path, maxBytes)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { root.Close() })
	return root
}

func openDir(t *testing.T, path string, maxBytes int64) *Dir {
	t.Helper()
	root := open(t, path, maxBytes)
	d, err := root.Dir("files", 100)
	if err != nil {
		t.Fatal(err)
	}
	return d
}

func put(t *testing.T, d *Dir, name, header, body string) {
	t.Helper()
	if err := d.Put(name, []byte(header), []byte(body)); err != nil {
		t.Fatalf("Put %s: %v", name, err)
	}
}

// killedWriterEnv makes the test binary write one record, start another and
// die without any clean-up.
const killedWriterEnv = "STATEDIR_TEST_KILLED_WRITER"

func TestMain(m *testing.M) {
	path := os.Getenv(killedWriterEnv)
	if path == "" {
		os.Exit(m.Run())
	}
	root, err := Open(path, 1<<20)
	if err != nil {
		panic(err)
	}
	d, err := root.Dir("files", 100)
	if err != nil {
		panic(err)
	}
	if err := d.Put("kept", []byte(`{"n":1}`), []byte("a\nbody")); err != nil {
		panic(err)
	}
	if err := os.WriteFile(filepath.Join(path, "files", tempPrefix+"half"), []byte("half"), 0o600); err != nil {
		panic(err)
	}
	self, _ := os.FindProcess(os.Getpid())
	_ = self.Kill()
	select {}
}

func TestARecordSurvivesAKill(t *testing.T) {
	path := t.TempDir()
	writer := exec.Command(os.Args[0])
	writer.Env = append(os.Environ(), killedWriterEnv+"="+path)
	if err := writer.Run(); err == nil || writer.ProcessState.ExitCode() != -1 {
		t.Fatalf("the writer was not killed: %v", err)
	}

	d := openDir(t, path, 1<<20)
	header, body, err := d.Get("kept")
	if err != nil || string(header) != `{"n":1}` || string(body) != "a\nbody" {
		t.Fatalf("after the kill: header %q, body %q, %v", header, body, err)
	}
	if _, err := os.Stat(filepath.Join(path, "files", tempPrefix+"half")); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("the unfinished write is still there: %v", err)
	}
}

func TestTheLimitCountsWhatIsOnTheDisk(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 3*BlockBytes)
	put(t, d, "a", "{}", "x")
	put(t, d, "b", "{}", string(make([]byte, BlockBytes)))
	if err := d.Put("c", []byte("{}"), nil); !errors.Is(err, ErrFull) {
		t.Fatalf("over the limit: %v", err)
	}
	if err := d.Put("a", []byte("{}"), make([]byte, BlockBytes)); !errors.Is(err, ErrFull) {
		t.Fatalf("a larger replacement over the limit: %v", err)
	}
	if _, body, _ := d.Get("a"); string(body) != "x" {
		t.Fatalf("a refused replacement changed the record to %q", body)
	}
	// A replacement counts once, and a deleted record not at all.
	put(t, d, "a", "{}", "y")
	if err := d.Delete("a"); err != nil {
		t.Fatal(err)
	}
	put(t, d, "c", "{}", "")
}

func TestTheLimitCountsWhatAnEarlierGatewayLeft(t *testing.T) {
	path := t.TempDir()
	root, err := Open(path, 2*BlockBytes)
	if err != nil {
		t.Fatal(err)
	}
	d, err := root.Dir("files", 100)
	if err != nil {
		t.Fatal(err)
	}
	put(t, d, "a", "{}", "x")
	root.Close()

	d = openDir(t, path, 2*BlockBytes)
	put(t, d, "b", "{}", "x")
	if err := d.Put("c", []byte("{}"), nil); !errors.Is(err, ErrFull) {
		t.Fatalf("over the limit: %v", err)
	}
}

// putFor is put for a record of owner.
func putFor(d *Dir, owner, name string, bodyBytes int) error {
	return d.PutFor(owner, name, []byte("{}"), make([]byte, bodyBytes))
}

// loadOwners is what a store does at the start: here a record's header is its
// owner.
func loadOwners(d *Dir) {
	d.Load(func(_ string, header []byte) (string, error) { return string(header), nil })
}

func TestTheShareOfOneOwnerCountsWholeBlocks(t *testing.T) {
	for _, tc := range []struct {
		name            string
		bodyBytes, fits int
	}{
		{"one byte", 1, 8},
		{"exactly one block", BlockBytes, 4}, // the header needs a second one
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := t.TempDir()
			d := openDir(t, path, 16*BlockBytes)
			d.LimitOwners(8*BlockBytes, 0)
			for n := range tc.fits {
				if err := d.PutFor("a", Name("a", strconv.Itoa(n)), []byte("a"), make([]byte, tc.bodyBytes)); err != nil {
					t.Fatalf("record %d of %d: %v", n+1, tc.fits, err)
				}
			}
			if err := putFor(d, "a", "one more", tc.bodyBytes); !errors.Is(err, ErrOwnerFull) {
				t.Fatalf("over the owner's share: %v", err)
			}
			// A replacement counts once.
			if err := d.PutFor("a", Name("a", "0"), []byte("a"), make([]byte, tc.bodyBytes)); err != nil {
				t.Fatalf("a replacement: %v", err)
			}
			if err := d.PutFor("b", "b", []byte("b"), make([]byte, tc.bodyBytes)); err != nil {
				t.Fatalf("another owner is refused: %v", err)
			}
			wantOnDisk(t, d)
			d.root.Close()

			// The same count after a restart, and after a delete.
			d = openDir(t, path, 16*BlockBytes)
			d.LimitOwners(8*BlockBytes, 0)
			loadOwners(d)
			wantOnDisk(t, d)
			if err := putFor(d, "a", "one more", tc.bodyBytes); !errors.Is(err, ErrOwnerFull) {
				t.Fatalf("over the owner's share after a restart: %v", err)
			}
			if err := d.Delete(Name("a", "0")); err != nil {
				t.Fatal(err)
			}
			if err := putFor(d, "a", "one more", tc.bodyBytes); err != nil {
				t.Fatalf("a deleted record still counts: %v", err)
			}
			wantOnDisk(t, d)
		})
	}
}

// wantOnDisk checks the sums against the files that are there.
func wantOnDisk(t *testing.T, d *Dir) {
	t.Helper()
	files, err := filepath.Glob(filepath.Join(d.path, "*"+recordSuffix))
	if err != nil {
		t.Fatal(err)
	}
	var want int64
	for _, f := range files {
		info, err := os.Stat(f)
		if err != nil {
			t.Fatal(err)
		}
		want += SizeOnDisk(info.Size())
	}
	var owned int64
	records := 0
	for _, u := range d.owners {
		owned += u.bytes
		records += u.records
	}
	if d.used != want || owned != want || records != len(files) {
		t.Fatalf("counted %d bytes, %d of owners in %d records; on the disk are %d bytes in %d", d.used, owned, records, want, len(files))
	}
}

func TestTheNumberOfRecordsOfOneOwnerHasALimit(t *testing.T) {
	d := openDir(t, t.TempDir(), 1<<20)
	d.LimitOwners(0, 2)
	for _, name := range []string{"1", "2", "2"} { // the third replaces the second
		if err := putFor(d, "a", name, 1); err != nil {
			t.Fatalf("record %s: %v", name, err)
		}
	}
	if err := putFor(d, "a", "3", 1); !errors.Is(err, ErrOwnerRecords) {
		t.Fatalf("over the number of records: %v", err)
	}
	if err := putFor(d, "b", "3", 1); err != nil {
		t.Fatalf("another owner is refused: %v", err)
	}
}

func TestARefusedOrFailedRecordDoesNotCount(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 1<<20)
	d.LimitOwners(2*BlockBytes, 0)
	if err := putFor(d, "a", "large", 2*BlockBytes); !errors.Is(err, ErrOwnerFull) {
		t.Fatal(err)
	}
	if err := os.RemoveAll(d.path); err != nil {
		t.Fatal(err)
	}
	if err := putFor(d, "a", "failed", 1); err == nil {
		t.Fatal("a write without a folder worked")
	}
	if d.used != 0 || len(d.owners) != 0 {
		t.Fatalf("%d bytes and %v still count", d.used, d.owners)
	}
}

func TestAFullDiskIsToldApart(t *testing.T) {
	for _, err := range []error{syscall.ENOSPC, syscall.EDQUOT} {
		if !noSpaceLeft(&os.PathError{Op: "write", Path: "x", Err: err}) {
			t.Errorf("%v is not seen as a full disk", err)
		}
	}
	if noSpaceLeft(&os.PathError{Op: "write", Path: "x", Err: syscall.EIO}) {
		t.Error("a failing disk counts as a full one")
	}
}

func TestARecordIsReadPieceByPiece(t *testing.T) {
	d := openDir(t, t.TempDir(), 1<<20)
	put(t, d, "a", `{"n":1}`, "first\nsecond")
	header, body, err := d.Open("a")
	if err != nil {
		t.Fatal(err)
	}
	defer body.Close()
	if string(header) != `{"n":1}` || body.Size != 12 {
		t.Fatalf("header %q, %d bytes", header, body.Size)
	}
	// A delete does not end a reading that has begun.
	if err := d.Delete("a"); err != nil {
		t.Fatal(err)
	}
	if got, err := io.ReadAll(body); err != nil || string(got) != "first\nsecond" {
		t.Fatalf("read %q, %v", got, err)
	}
	if _, _, err := d.Open("a"); !errors.Is(err, fs.ErrNotExist) {
		t.Fatalf("a deleted record: %v", err)
	}
}

// captureLog gives the log lines written until the test ends.
func captureLog(t *testing.T) *bytes.Buffer {
	t.Helper()
	var out bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&out, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	return &out
}

func TestADamagedRecordIsNeverGivenOutAndIsSetAside(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 1<<20)
	for _, name := range []string{"whole", "refused", "cut", "longer", "no line", "empty", "no size"} {
		put(t, d, name, name, "the body")
	}
	change := func(name string, change func([]byte) []byte) {
		data, err := os.ReadFile(d.file(name))
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(d.file(name), change(data), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	change("cut", func(b []byte) []byte { return b[:len(b)-1] })
	change("longer", func(b []byte) []byte { return append(b, 'x') })
	change("no line", func(b []byte) []byte { return b[:3] })
	change("empty", func([]byte) []byte { return nil })
	change("no size", func(b []byte) []byte { return b[2:] })
	damaged := []string{"cut", "longer", "no line", "empty", "no size"}
	for _, name := range damaged {
		if header, body, err := d.Get(name); !errors.Is(err, ErrDamaged) || !strings.Contains(err.Error(), name+recordSuffix) {
			t.Errorf("%s is given out as %q %q, %v", name, header, body, err)
		}
	}
	d.root.Close()

	out := captureLog(t)
	d = openDir(t, path, 1<<20)
	d.Load(func(name string, _ []byte) (string, error) {
		if name == "refused" {
			return "", errors.New("not one of ours")
		}
		return "a", nil
	})
	wantOnDisk(t, d)
	if len(d.records) != 1 || d.Size("whole") == 0 {
		t.Fatalf("after the start: %v", d.records)
	}
	for _, name := range append(damaged, "refused") {
		if _, err := os.Stat(filepath.Join(d.path, unreadableDir, name+recordSuffix)); err != nil {
			t.Errorf("%s was not set aside: %v", name, err)
		}
	}
	if lines := strings.Count(out.String(), "\n"); lines != 1 || !strings.Contains(out.String(), "records=6") {
		t.Fatalf("%d log lines, want one that names 6 records:\n%s", lines, out)
	}
}

func TestRemoveSetAsideTakesOnlyOldRecords(t *testing.T) {
	d := openDir(t, t.TempDir(), 1<<20)
	folder := filepath.Join(d.path, unreadableDir)
	stuck := filepath.Join("b"+recordSuffix, "x") // a folder that is not empty cannot be removed
	if err := os.MkdirAll(filepath.Dir(filepath.Join(folder, stuck)), 0o700); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	for _, name := range []string{"a" + recordSuffix, stuck, "c" + recordSuffix, "new" + recordSuffix, "note.txt"} {
		if err := os.WriteFile(filepath.Join(folder, name), nil, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"a" + recordSuffix, "b" + recordSuffix, "c" + recordSuffix, "note.txt"} {
		if err := os.Chtimes(filepath.Join(folder, name), now.Add(-time.Hour), now.Add(-time.Hour)); err != nil {
			t.Fatal(err)
		}
	}
	out := captureLog(t)
	if err := d.RemoveSetAside(now.Add(-time.Minute)); err == nil {
		t.Error("no error for the record that cannot be removed")
	}
	var left []string
	entries, err := os.ReadDir(folder)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range entries {
		left = append(left, e.Name())
	}
	if want := []string{"b" + recordSuffix, "new" + recordSuffix, "note.txt"}; !slices.Equal(left, want) {
		t.Errorf("left: %v, want %v", left, want)
	}
	if !strings.Contains(out.String(), "records=2") {
		t.Errorf("the log does not say how many went: %s", out)
	}
}

func TestLoadGivesEveryRecordOnceAndOneAtATime(t *testing.T) {
	path := t.TempDir()
	before := openDir(t, path, 1<<30)
	const records = 300
	for i := range records {
		owner := strconv.Itoa(i % 3)
		if err := before.PutFor(owner, Name(owner, strconv.Itoa(i)), []byte(owner), []byte("body")); err != nil {
			t.Fatal(err)
		}
	}
	if err := before.root.Close(); err != nil {
		t.Fatal(err)
	}

	after := openDir(t, path, 1<<30)
	seen := make(map[string]int) // without a lock: the race detector sees two calls at a time
	after.Load(func(name string, header []byte) (string, error) {
		seen[name]++
		return string(header), nil
	})
	if len(seen) != records {
		t.Errorf("%d of %d records were given", len(seen), records)
	}
	for name, times := range seen {
		if times != 1 {
			t.Errorf("record %s was given %d times", name, times)
		}
	}
	for owner, use := range after.owners {
		if use.records != records/3 {
			t.Errorf("owner %s has %d records, want %d", owner, use.records, records/3)
		}
	}
}

func TestARecordTheDiskDoesNotGiveNowStays(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 1<<20)
	put(t, d, "a", "{}", "x")
	// A folder in place of the file opens, and then cannot be read.
	if err := os.Remove(d.file("a")); err != nil {
		t.Fatal(err)
	}
	if err := os.Mkdir(d.file("a"), 0o700); err != nil {
		t.Fatal(err)
	}
	captureLog(t)
	loadOwners(d)
	if _, err := os.Stat(d.file("a")); err != nil || d.Size("a") == 0 {
		t.Fatalf("the record is gone: %v, %d bytes", err, d.Size("a"))
	}
}

func TestTwoGatewaysNeverShareAFolder(t *testing.T) {
	path := t.TempDir()
	first := open(t, path, 1<<20)
	if _, err := Open(path, 1<<20); !errors.Is(err, ErrInUse) {
		t.Fatalf("a second gateway on the same folder: %v", err)
	}
	// The folder is free when its last user has closed it.
	first.Hold()
	first.Close()
	if _, err := Open(path, 1<<20); !errors.Is(err, ErrInUse) {
		t.Fatalf("while a part of the gateway still holds the folder: %v", err)
	}
	first.Close()
	open(t, path, 1<<20)
}

// dirOnly keeps a Dir and nothing else, as a store does.
func dirOnly(t *testing.T, path string) *Dir {
	t.Helper()
	root, err := Open(path, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	d, err := root.Dir("files", 100)
	if err != nil {
		t.Fatal(err)
	}
	return d
}

func TestAFolderInUseStaysLocked(t *testing.T) {
	path := t.TempDir()
	d := dirOnly(t, path)
	for range 5 {
		runtime.GC()
		time.Sleep(5 * time.Millisecond) // a file nobody refers to is closed in the background
	}
	if _, err := Open(path, 1<<20); !errors.Is(err, ErrInUse) {
		t.Fatalf("a second gateway after some time: %v", err)
	}
	put(t, d, "a", "{}", "x")
}

func TestOnlyTheGatewayCanReadTheFolder(t *testing.T) {
	path := filepath.Join(t.TempDir(), "gateway")
	d := openDir(t, path, 1<<20)
	put(t, d, "a", "{}", "x")
	for file, want := range map[string]fs.FileMode{path: 0o700, d.path: 0o700, d.file("a"): 0o600} {
		info, err := os.Stat(file)
		if err != nil {
			t.Fatal(err)
		}
		if got := info.Mode().Perm(); got != want {
			t.Errorf("%s has mode %o, want %o", file, got, want)
		}
	}
}

func TestNamesKeepIDsApartAndOutOfPaths(t *testing.T) {
	if Name("ab", "c") == Name("a", "bc") {
		t.Fatal("two different records share a name")
	}
	if name := Name("../../etc", "x"); filepath.Base(name) != name || len(name) != 64 {
		t.Fatalf("name %q", name)
	}
}

func TestRemoveOwnerLeavesNothingOfItAndEverythingOfTheOthers(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 1<<20)
	for _, name := range []string{"a1", "a2", "b1"} {
		owner := map[byte]string{'a': "alpha", 'b': "beta"}[name[0]]
		if err := d.PutFor(owner, name, []byte(`{"org_id":"`+owner+`"}`), []byte("body")); err != nil {
			t.Fatal(err)
		}
	}
	// Two that a start set aside: one says whose it was.
	aside := filepath.Join(d.path, unreadableDir)
	if err := os.Mkdir(aside, 0o700); err != nil {
		t.Fatal(err)
	}
	for name, content := range map[string]string{"cut": "9 {\"org_id\":\"alpha\"}\nbod", "beta": "9 {\"org_id\":\"beta\"}\nalpha", "empty": ""} {
		if err := os.WriteFile(filepath.Join(aside, name+recordSuffix), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}

	if records, others, err := RecordsOf(path, "alpha", "files", "none"); records != 3 || others != 1 || err != nil {
		t.Fatalf("RecordsOf = %d, %d, %v; want 3, 1", records, others, err)
	}
	d.RefuseOwner("alpha", true)
	removed, others, err := d.RemoveOwner("alpha")
	if removed != 3 || others != 1 || err != nil {
		t.Fatalf("removed %d, left %d, %v; want 3, 1", removed, others, err)
	}
	if records, _, err := RecordsOf(path, "alpha", "files"); records != 0 || err != nil {
		t.Fatalf("RecordsOf after the removal = %d, %v", records, err)
	}
	if d.Size("a1")+d.Size("a2") != 0 || d.Size("b1") == 0 {
		t.Fatalf("records after the removal: %v", d.records)
	}
	wantOnDisk(t, d)
	if left, _ := filepath.Glob(filepath.Join(aside, "*")); len(left) != 2 {
		t.Fatalf("set aside after the removal: %v", left)
	}
	if err := d.PutFor("alpha", "a3", nil, nil); !errors.Is(err, ErrOwnerRemoved) {
		t.Fatalf("a new record of the removed owner: %v", err)
	}
	if err := d.PutFor("beta", "b2", nil, nil); err != nil {
		t.Fatal(err)
	}
	if removed, _, err := d.RemoveOwner("alpha"); removed != 0 || err != nil {
		t.Fatalf("the second time: %d, %v", removed, err)
	}
	d.removed["alpha"] = time.Now().Add(-RefuseFor - time.Second)
	if err := d.PutFor("alpha", "a3", nil, nil); err != nil {
		t.Fatalf("after the hour: %v", err)
	}
	d.RefuseOwner("alpha", true)
	d.RefuseOwner("alpha", false)
	if err := d.PutFor("alpha", "a4", nil, nil); err != nil {
		t.Fatalf("after the refusal was lifted: %v", err)
	}
}

// A record that the disk did not give at the start has no owner yet. It may be
// the owner's, so the removal is not complete without it.
func TestRemoveOwnerReadsAgainWhatLoadCouldNotRead(t *testing.T) {
	path := t.TempDir()
	before := openDir(t, path, 1<<20)
	for name, owner := range map[string]string{"a1": "alpha", "a2": "alpha", "b1": "beta"} {
		if err := before.PutFor(owner, name, []byte(`{"org_id":"`+owner+`"}`), []byte("body")); err != nil {
			t.Fatal(err)
		}
	}
	if err := before.root.Close(); err != nil {
		t.Fatal(err)
	}
	// A folder in place of the file opens, and then cannot be read.
	kept := map[string][]byte{}
	for _, name := range []string{"a2", "b1"} {
		content, err := os.ReadFile(before.file(name))
		if err != nil {
			t.Fatal(err)
		}
		kept[name] = content
		if err := errors.Join(os.Remove(before.file(name)), os.Mkdir(before.file(name), 0o700)); err != nil {
			t.Fatal(err)
		}
	}
	captureLog(t)
	d := openDir(t, path, 1<<20)
	d.Load(func(name string, _ []byte) (string, error) {
		return map[byte]string{'a': "alpha", 'b': "beta"}[name[0]], nil
	})
	if removed, _, err := d.RemoveOwner("alpha"); removed != 0 || err == nil || d.Size("a1") == 0 {
		t.Fatalf("with a record that cannot be read: %d removed, %v", removed, err)
	}
	for name, content := range kept {
		if err := errors.Join(os.Remove(d.file(name)), os.WriteFile(d.file(name), content, 0o600)); err != nil {
			t.Fatal(err)
		}
	}
	if removed, others, err := d.RemoveOwner("alpha"); removed != 2 || others != 0 || err != nil {
		t.Fatalf("once it can be read: %d, %d, %v; want 2, 0", removed, others, err)
	}
	if left, _, err := RecordsOf(path, "beta", "files"); left != 1 || err != nil {
		t.Fatalf("records of the other owner: %d, %v", left, err)
	}
}

func TestWhoseARecordIs(t *testing.T) {
	for line, want := range map[string][2]bool{
		`9 {"org_id":"alpha","meta":{}}`:                               {true, true},
		`9 {"org_id":"alpha2","meta":{"filename":"alpha"}}`:            {false, true},
		`9 {"org_id":"beta","meta":{"filename":"\"org_id\":\"alpha"}}`: {false, true},
		`9 {"org_id":"alp`: {false, false},
		"":                 {false, false},
	} {
		if is, known := ownerIn([]byte(line), "alpha"); is != want[0] || known != want[1] {
			t.Errorf("%s: %v, %v; want %v", line, is, known, want)
		}
	}
}

func TestRemoveOwnerMissesNoRecordThatIsBeingWritten(t *testing.T) {
	d := openDir(t, t.TempDir(), 1<<30)
	var writers sync.WaitGroup
	written := make(chan struct{}, 1)
	for w := range 8 {
		writers.Go(func() {
			for i := 0; ; i++ {
				err := d.PutFor("alpha", fmt.Sprintf("a-%d-%d", w, i), nil, []byte("body"))
				if errors.Is(err, ErrOwnerRemoved) {
					return
				}
				if err != nil {
					t.Error(err)
					return
				}
				select {
				case written <- struct{}{}:
				default:
				}
			}
		})
	}
	<-written
	d.RefuseOwner("alpha", true)
	removed, _, err := d.RemoveOwner("alpha")
	writers.Wait()
	if removed == 0 || err != nil {
		t.Fatalf("removed %d, %v", removed, err)
	}
	if left, _ := filepath.Glob(filepath.Join(d.path, "*")); len(left) != 0 || len(d.records) != 0 || d.used != 0 {
		t.Fatalf("left after the removal: %v, %d bytes counted", left, d.used)
	}
}

func TestRootPath(t *testing.T) {
	var nilRoot *Root
	if got := nilRoot.Path(); got != "" {
		t.Fatalf("nil Root.Path() = %q, want empty", got)
	}
	dir := t.TempDir()
	root, err := Open(dir, 1<<20)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	defer root.Close()
	if got := root.Path(); got != dir {
		t.Fatalf("Root.Path() = %q, want %q", got, dir)
	}
}
