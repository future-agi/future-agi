package statedir

import (
	"errors"
	"io/fs"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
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
	d := openDir(t, path, 3*blockBytes)
	put(t, d, "a", "{}", "x")
	put(t, d, "b", "{}", string(make([]byte, blockBytes)))
	if err := d.Put("c", []byte("{}"), nil); !errors.Is(err, ErrFull) {
		t.Fatalf("over the limit: %v", err)
	}
	if err := d.Put("a", []byte("{}"), make([]byte, blockBytes)); !errors.Is(err, ErrFull) {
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
	root, err := Open(path, 2*blockBytes)
	if err != nil {
		t.Fatal(err)
	}
	d, err := root.Dir("files", 100)
	if err != nil {
		t.Fatal(err)
	}
	put(t, d, "a", "{}", "x")
	root.Close()

	d = openDir(t, path, 2*blockBytes)
	put(t, d, "b", "{}", "x")
	if err := d.Put("c", []byte("{}"), nil); !errors.Is(err, ErrFull) {
		t.Fatalf("over the limit: %v", err)
	}
}

func TestLoadRemovesOnlyWhatIsRefused(t *testing.T) {
	path := t.TempDir()
	d := openDir(t, path, 1<<20)
	put(t, d, "old", "old", "")
	put(t, d, "new", "new", "")
	if err := os.WriteFile(filepath.Join(path, "files", "broken"+recordSuffix), []byte("no header line"), 0o600); err != nil {
		t.Fatal(err)
	}
	d.sizes["broken"] = blockBytes

	seen := map[string]string{}
	d.Load(func(name string, header []byte) bool {
		seen[name] = string(header)
		return name != "old"
	})
	if len(seen) != 2 || seen["old"] != "old" || seen["new"] != "new" {
		t.Fatalf("Load gave %v", seen)
	}
	for name, want := range map[string]bool{"old": false, "new": true, "broken": true} {
		if _, err := os.Stat(d.file(name)); (err == nil) != want {
			t.Errorf("%s on the disk: %v, want %v", name, err == nil, want)
		}
	}
}

func TestTwoGatewaysNeverShareAFolder(t *testing.T) {
	path := t.TempDir()
	first := open(t, path, 1<<20)
	if _, err := Open(path, 1<<20); err == nil {
		t.Fatal("a second gateway opened the same folder")
	}
	first.Close()
	open(t, path, 1<<20)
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
