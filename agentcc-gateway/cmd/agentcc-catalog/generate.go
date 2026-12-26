package main

import (
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/bundle"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/emit"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/liveness"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/overlay"
)

// Paths under the catalog directory.
const (
	distDir       = "dist"
	bundlePath    = "dist/catalog.json"
	bundleGzPath  = "dist/catalog.json.gz"
	emitDir       = "dist/emit"
	deadHostsFile = "dead-hosts.json"
)

// activeBundlePath returns dist/catalog.json.gz when the repository ships the
// compressed bundle without an uncompressed dist/catalog.json beside it.
func activeBundlePath(fsys fs.FS) string {
	if _, err := fs.Stat(fsys, bundlePath); err == nil {
		return bundlePath
	}
	if _, err := fs.Stat(fsys, bundleGzPath); err == nil {
		return bundleGzPath
	}
	return bundlePath
}

// djangoReadme is the hand-written file beside the Django copy.
const djangoReadme = "README.md"

// outputs is everything build writes under the catalog directory, keyed by
// slash path; the Django copy is a copy of files[bundlePath]. ossLeftOut and
// serverJSONLeftOut are what oss-registry.json and server-json leave out, for
// build's report.
type outputs struct {
	bundle       *bundle.Bundle
	bundleKey    string
	files        map[string][]byte
	ossLeftOut   []emit.OSSLeftOut
	pruneSummary liveness.PruneSummary
	// serverJSONLeftOut is what emit/server-json leaves out.
	serverJSONLeftOut []emit.ServerJSONLeftOut
}

func loadDeadHosts(fsys fs.FS, flagValue string) (*liveness.DeadHostsFile, error) {
	if flagValue == "" {
		return nil, nil
	}
	var data []byte
	var err error
	if flagValue == "auto" {
		data, err = fs.ReadFile(fsys, deadHostsFile)
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
	} else {
		data, err = os.ReadFile(flagValue)
	}
	if err != nil {
		return nil, fmt.Errorf("read dead-hosts %s: %w", flagValue, err)
	}
	df, err := liveness.ParseDeadHostsFile(data)
	if err != nil {
		return nil, fmt.Errorf("dead-hosts %s: %w", flagValue, err)
	}
	return df, nil
}

// sources loads the catalog's records and runs every check a record must
// pass before anything is generated: the schema and L0 (manifest.LoadDir),
// L1, the open-data rule, the shared vendor MCP endpoint lint, and no price
// overlay anywhere in the catalog.
func sources(fsys fs.FS) (*manifest.Catalog, error) {
	return sourcesAllowing(fsys, false)
}

// sourcesAllowing is sources, except that allowTest admits test-only records
// (lifecycle status test). Without it a catalog holding one is refused: the
// repository's catalog and its bundle never carry a mock connector; only a
// staging catalog directory built with --allow-test-apps does.
func sourcesAllowing(fsys fs.FS, allowTest bool) (*manifest.Catalog, error) {
	cat, err := manifest.LoadDir(fsys)
	if err != nil {
		return nil, fmt.Errorf("the catalog's records are not valid:\n%w", err)
	}
	if err := manifest.CheckL1(cat); err != nil {
		return nil, fmt.Errorf("the catalog's records fail L1:\n%w", err)
	}
	if err := manifest.CheckPublic(cat); err != nil {
		return nil, err
	}
	if err := manifest.CheckSharedMCPURLs(cat); err != nil {
		return nil, fmt.Errorf("the catalog lists one vendor MCP endpoint under several apps:\n%w", err)
	}
	if testOnly := manifest.TestOnly(cat); len(testOnly) > 0 && !allowTest {
		return nil, fmt.Errorf("the catalog holds test-only records (%s): they never enter the repository's catalog or its bundle; "+
			"pass --allow-test-apps only to build a staging catalog directory", strings.Join(testOnly, ", "))
	}
	if err := noOverlay(fsys, ""); err != nil {
		return nil, err
	}
	return cat, nil
}

// noOverlay refuses an overlay document anywhere in fsys: overlay data is
// private and never enters the catalog, a bundle or the repository.
func noOverlay(fsys fs.FS, where string) error {
	found, err := overlay.FindDocuments(fsys)
	if err != nil {
		return err
	}
	if len(found) > 0 {
		for i, p := range found {
			found[i] = filepath.Join(where, p)
		}
		return fmt.Errorf("%s holds price overlay data (%s), which never enters the catalog or the repository: move it to the operator's overlay directory",
			strings.Join(found, ", "), overlay.Schema)
	}
	return nil
}

// lastBundle reads the committed dist/catalog.json, which is the last
// published bundle, and its records as a catalog; both nil when there is
// none.
func lastBundle(fsys fs.FS) (*bundle.Bundle, *manifest.Catalog, error) {
	bp := activeBundlePath(fsys)
	prev, err := bundle.ReadFile(fsys, bp)
	if err != nil || prev == nil {
		return nil, nil, err
	}
	cat, err := prev.Catalog()
	if err != nil {
		return nil, nil, fmt.Errorf("%s, the last published bundle, is not valid: %w", bp, err)
	}
	return prev, cat, nil
}

// generate builds every output in memory. The bundle keeps the last one's
// version and source commit when its records are unchanged; otherwise it
// takes the next version for date and the commit commit returns. A changed
// record must move its version as L1's semver rule requires.
func generate(fsys fs.FS, allowTest bool, deadHosts *liveness.DeadHostsFile, date time.Time, commit func() (string, error)) (*outputs, error) {
	src, err := sourcesAllowing(fsys, allowTest)
	if err != nil {
		return nil, err
	}
	filtered := src
	var pruneSummary liveness.PruneSummary
	if deadHosts != nil {
		rep := liveness.ReportFromDeadHosts(src, deadHosts, true)
		filtered, pruneSummary = liveness.FilterReachable(src, rep)
	}
	prev, prevCat, err := lastBundle(fsys)
	if err != nil {
		return nil, err
	}
	b, err := bundle.Build(fsys, filtered, prev, date, commit)
	if err != nil {
		return nil, err
	}
	cat, err := b.Catalog()
	if err != nil {
		return nil, err
	}
	// The records the bundle was built from, not an earlier read of them.
	if testOnly := manifest.TestOnly(cat); len(testOnly) > 0 && !allowTest {
		return nil, fmt.Errorf("the bundle holds test-only records (%s): pass --allow-test-apps only to build a staging catalog directory", strings.Join(testOnly, ", "))
	}
	if prevCat != nil {
		prevForBump := prevCat
		if deadHosts != nil && len(pruneSummary.UpdatedDefaults) > 0 {
			prevForBump, _ = liveness.FilterReachable(prevCat, liveness.ReportFromDeadHosts(prevCat, deadHosts, true))
		}
		if err := bundle.CheckBumps(prevForBump, cat); err != nil {
			return nil, fmt.Errorf("a record changed since %s without the version bump L1 requires:\n%w", bundlePath, err)
		}
	}
	emitted, err := emit.All(cat, emit.Meta{Version: b.Version, SHA256: b.SHA256})
	if err != nil {
		return nil, err
	}
	data, err := b.Encode()
	if err != nil {
		return nil, err
	}
	bp := activeBundlePath(fsys)
	bundleBytes := data
	if bp == bundleGzPath {
		bundleBytes, err = bundle.GzipDeterministic(data)
		if err != nil {
			return nil, err
		}
	}
	leftOut := emit.OSSLeftOutServers(cat)
	sjLeftOut := emit.ServerJSONLeftOutServers(cat)
	files := map[string][]byte{bp: bundleBytes, distReadmePath: distReadme(b, leftOut, sjLeftOut, pruneSummary)}
	for p, data := range emitted {
		files[emitDir+"/"+p] = data
	}
	return &outputs{bundle: b, bundleKey: bp, files: files, ossLeftOut: leftOut, pruneSummary: pruneSummary, serverJSONLeftOut: sjLeftOut}, nil
}

// sourcesOnlyMeta names no real bundle: checkSourcesOnly runs the emitters
// for their refusals only and discards what they write.
var sourcesOnlyMeta = emit.Meta{Version: "0000.00.00.0", SHA256: strings.Repeat("0", 64)}

// checkSourcesOnly is what a data lane runs (§2.5): the records' checks,
// their version bumps against the committed bundle (when there is one), and
// every emitter's refusals, without regenerating the files the integrator
// owns. The emitters are pure, so running them writes nothing; a record one
// of them refuses fails here as it would fail build at the wave merge.
func checkSourcesOnly(fsys fs.FS, allowTest bool) error {
	src, err := sourcesAllowing(fsys, allowTest)
	if err != nil {
		return err
	}
	_, prevCat, err := lastBundle(fsys)
	if err != nil {
		return err
	}
	apps, providers, platforms, err := bundle.Records(fsys, src)
	if err != nil {
		return err
	}
	cur, err := (&bundle.Bundle{Apps: apps, Providers: providers, Platforms: platforms}).Catalog()
	if err != nil {
		return err
	}
	if prevCat != nil {
		if err := bundle.CheckBumps(prevCat, cur); err != nil {
			return fmt.Errorf("a record changed since %s without the version bump L1 requires:\n%w", bundlePath, err)
		}
	}
	if _, err := emit.All(cur, sourcesOnlyMeta); err != nil {
		return fmt.Errorf("build would refuse the catalog's records:\n%w", err)
	}
	return nil
}

// errStale is what check reports when the records changed after the last
// build.
var errStale = errors.New("the records changed since dist/catalog.json was built")

// check regenerates every output and compares it, byte for byte, with what
// is on disk: dist/** and the Django copy. It needs no clock and no git: a
// fresh bundle keeps its version and source commit.
func check(catalogDir, djangoCopy string, allowTest bool, deadHosts *liveness.DeadHostsFile) error {
	fsys := os.DirFS(catalogDir)
	out, err := generate(fsys, allowTest, deadHosts, time.Time{}, func() (string, error) { return "", errStale })
	if errors.Is(err, errStale) {
		bp := activeBundlePath(fsys)
		if _, statErr := fs.Stat(fsys, bp); errors.Is(statErr, fs.ErrNotExist) {
			return fmt.Errorf("%s is missing: run go run ./cmd/agentcc-catalog build", filepath.Join(catalogDir, bp))
		}
		return fmt.Errorf("%s is stale: %w", filepath.Join(catalogDir, bp), err)
	}
	if err != nil {
		return err
	}
	var problems []string
	for _, p := range sortedKeys(out.files) {
		disk, err := os.ReadFile(filepath.Join(catalogDir, filepath.FromSlash(p)))
		switch {
		case errors.Is(err, fs.ErrNotExist):
			problems = append(problems, p+" is missing")
		case err != nil:
			problems = append(problems, err.Error())
		case string(disk) != string(out.files[p]):
			problems = append(problems, p+" is stale")
		}
	}
	extra, err := filesUnder(catalogDir, distDir)
	if err != nil {
		return err
	}
	for _, p := range extra {
		if _, ok := out.files[p]; !ok {
			problems = append(problems, p+" is not written by build")
		}
	}
	if djangoCopy != "" {
		problems = append(problems, checkDjangoCopy(djangoCopy, out.files[out.bundleKey])...)
	}
	if len(problems) > 0 {
		return fmt.Errorf("the generated files are out of date (run: go run ./cmd/agentcc-catalog build):\n  %s", strings.Join(problems, "\n  "))
	}
	return nil
}

// checkDjangoCopy compares the Django copy with the bundle, and keeps its
// directory to the copy and its README.
func checkDjangoCopy(path string, want []byte) []string {
	var problems []string
	disk, err := os.ReadFile(path)
	switch {
	case errors.Is(err, fs.ErrNotExist):
		problems = append(problems, path+" (the Django copy) is missing")
	case err != nil:
		problems = append(problems, err.Error())
	case string(disk) != string(want):
		msg := path + " (the Django copy) differs from " + bundlePath
		if drift := describeDjangoDrift(disk, want); drift != "" {
			msg += " (" + drift + ")"
		}
		problems = append(problems, msg)
	}
	dir := filepath.Dir(path)
	entries, err := os.ReadDir(dir)
	if err != nil {
		return append(problems, err.Error())
	}
	for _, e := range entries {
		if e.Name() != filepath.Base(path) && e.Name() != djangoReadme {
			problems = append(problems, filepath.Join(dir, e.Name())+" is not the Django copy or its README")
		}
	}
	return problems
}

// write writes every output, removes any other file under dist/, and
// writes the Django copy.
func write(catalogDir, djangoCopy string, out *outputs) error {
	for _, p := range sortedKeys(out.files) {
		target := filepath.Join(catalogDir, filepath.FromSlash(p))
		if err := ensureNoSymlinkPath(catalogDir, target); err != nil {
			return err
		}
		if err := writeFile(target, out.files[p]); err != nil {
			return err
		}
	}
	extra, err := filesUnder(catalogDir, distDir)
	if err != nil {
		return err
	}
	for _, p := range extra {
		if _, ok := out.files[p]; !ok {
			if err := os.Remove(filepath.Join(catalogDir, filepath.FromSlash(p))); err != nil {
				return err
			}
		}
	}
	if err := removeEmptyDirs(filepath.Join(catalogDir, distDir)); err != nil {
		return err
	}
	if djangoCopy != "" {
		return writeFile(djangoCopy, out.files[out.bundleKey])
	}
	return nil
}

func ensureNoSymlinkPath(root, target string) error {
	cleanRoot := filepath.Clean(root)
	cleanTarget := filepath.Clean(target)
	rel, err := filepath.Rel(cleanRoot, cleanTarget)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(filepath.Separator)) {
		return fmt.Errorf("%s escapes root %s", target, root)
	}
	cur := cleanRoot
	for _, seg := range strings.Split(rel, string(filepath.Separator)) {
		if seg == "" || seg == "." {
			continue
		}
		cur = filepath.Join(cur, seg)
		fi, err := os.Lstat(cur)
		if err != nil {
			if errors.Is(err, fs.ErrNotExist) {
				continue
			}
			return err
		}
		if fi.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("%s is a symlink; refusing to follow symlinks", cur)
		}
	}
	return nil
}

func writeFile(path string, data []byte) error {
	dir := filepath.Dir(path)
	if fi, err := os.Lstat(dir); err == nil && fi.Mode()&os.ModeSymlink != 0 {
		return fmt.Errorf("%s is a symlink; refusing to write through symlink", dir)
	}
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	if fi, err := os.Lstat(path); err == nil {
		if fi.Mode()&os.ModeSymlink != 0 || !fi.Mode().IsRegular() {
			return fmt.Errorf("%s is not a regular file; refusing to overwrite", path)
		}
	} else if !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return err
	}
	defer root.Close()
	f, err := root.OpenFile(filepath.Base(path), os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644)
	if err != nil {
		return err
	}
	_, writeErr := f.Write(data)
	closeErr := f.Close()
	if writeErr != nil {
		return writeErr
	}
	return closeErr
}

// filesUnder lists the regular files under root/dir as slash paths
// relative to root.
func filesUnder(root, dir string) ([]string, error) {
	var out []string
	err := filepath.WalkDir(filepath.Join(root, dir), func(p string, d fs.DirEntry, err error) error {
		if errors.Is(err, fs.ErrNotExist) {
			return nil
		}
		if err != nil || d.IsDir() {
			return err
		}
		rel, err := filepath.Rel(root, p)
		if err != nil {
			return err
		}
		out = append(out, filepath.ToSlash(rel))
		return nil
	})
	slices.Sort(out)
	return out, err
}

// removeEmptyDirs removes the directories under root that hold nothing.
func removeEmptyDirs(root string) error {
	var dirs []string
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err == nil && d.IsDir() && p != root {
			dirs = append(dirs, p)
		}
		return err
	})
	if err != nil {
		return err
	}
	slices.Reverse(dirs) // children first
	for _, d := range dirs {
		if entries, err := os.ReadDir(d); err == nil && len(entries) == 0 {
			if err := os.Remove(d); err != nil {
				return err
			}
		}
	}
	return nil
}

func sortedKeys(m map[string][]byte) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}
