package manifest

import (
	"errors"
	"fmt"
	"io"
	"io/fs"
	"runtime"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"unicode/utf8"
)

// maxFileBytes bounds what LoadDir reads from one file.
const maxFileBytes = 16 << 20

// LoadDir reads the catalog in fsys: apps/<app-id>/app.yaml,
// apps/<app-id>/providers/<provider-id>.yaml, and beside each provider
// tools.generated.json, tools.yaml, fixtures/** and evals/**; and
// platforms/<platform-id>.yaml. apps/ and platforms/ are optional; other
// top-level entries (schema/, dist/, README.md) are not records.
//
// Every file is scanned for secret-shaped values, and a record that holds
// one is not decoded further. Records are decoded strictly and checked
// against the schema and L0. A returned *Catalog is L0-clean; on any problem
// LoadDir returns nil and every problem it found, each naming its file and
// none quoting a secret.
func LoadDir(fsys fs.FS) (*Catalog, error) {
	l := &loader{fsys: fsys, apps: map[string]*App{}, appDirSeen: map[string]bool{},
		generated:        map[string]*ToolsGenerated{},
		generatedSeen:    map[string]bool{},
		toolsOverlaySeen: map[string]bool{},
		specFixtureSeen:  map[string]bool{},
		providerDirs:     map[string]string{}}
	var files []walkedFile
	for _, root := range []string{"apps", "platforms"} {
		if _, err := fs.Stat(fsys, root); errors.Is(err, fs.ErrNotExist) {
			continue
		}
		if err := fs.WalkDir(fsys, root, func(path string, d fs.DirEntry, err error) error {
			if err != nil {
				l.fail("%s: %v", path, err)
				return nil
			}
			if d.IsDir() || d.Name() == ".DS_Store" {
				return nil
			}
			info, err := d.Info()
			if err != nil {
				l.fail("%s: %v", path, err)
				return nil
			}
			if info.Size() > maxFileBytes {
				l.fail("%s: is larger than %d bytes", path, maxFileBytes)
				return nil
			}
			files = append(files, walkedFile{path: path})
			return nil
		}); err != nil {
			l.errs = append(l.errs, err)
		}
	}
	results := make([]fileResult, len(files))
	workers := runtime.GOMAXPROCS(0)
	if workers < 1 {
		workers = 1
	}
	if workers > len(files) {
		workers = len(files)
	}
	if workers <= 1 {
		for i, f := range files {
			results[i] = loadOneFile(fsys, f.path)
		}
	} else {
		var next atomic.Int64
		var wg sync.WaitGroup
		wg.Add(workers)
		for range workers {
			go func() {
				defer wg.Done()
				for {
					idx := int(next.Add(1) - 1)
					if idx >= len(files) {
						return
					}
					results[idx] = loadOneFile(fsys, files[idx].path)
				}
			}()
		}
		wg.Wait()
	}
	for _, r := range results {
		l.applyResult(r)
	}
	cat := l.assemble()
	if len(l.errs) > 0 {
		return nil, redacted(errors.Join(l.errs...))
	}
	if errs := checkCatalog(cat); len(errs) > 0 {
		return nil, redacted(errors.Join(errs...))
	}
	return cat, nil
}

type walkedFile struct {
	path string
}

type fileResult struct {
	errs            []error
	appDir          string
	appKey          string
	app             *App
	provider        *Provider
	platform        *Platform
	providerDirK    string
	providerDirV    string
	generatedKey    string
	generatedSeen   bool
	generated       *ToolsGenerated
	toolsOverlayKey string
	specFixtureKey  string
}

type loader struct {
	fsys             fs.FS
	errs             []error
	apps             map[string]*App
	appDirs          []string // directories under apps/ that hold any file
	appDirSeen       map[string]bool
	providers        []*Provider
	platforms        []*Platform
	generated        map[string]*ToolsGenerated // by "<app>/<provider>"
	generatedSeen    map[string]bool            // a tools.generated.json exists, parsed or not
	toolsOverlaySeen map[string]bool            // a tools.yaml overlay exists
	specFixtureSeen  map[string]bool            // a file under fixtures/spec/ exists
	providerDirs     map[string]string          // "<app>/<provider>" -> a file inside it
}

func (l *loader) fail(format string, args ...any) {
	l.errs = append(l.errs, fmt.Errorf(format, args...))
}

func (l *loader) applyResult(r fileResult) {
	l.errs = append(l.errs, r.errs...)
	if r.appDir != "" && !l.appDirSeen[r.appDir] {
		l.appDirSeen[r.appDir] = true
		l.appDirs = append(l.appDirs, r.appDir)
	}
	if r.providerDirK != "" {
		l.providerDirs[r.providerDirK] = r.providerDirV
	}
	if r.generatedSeen {
		l.generatedSeen[r.generatedKey] = true
	}
	if r.toolsOverlayKey != "" {
		l.toolsOverlaySeen[r.toolsOverlayKey] = true
	}
	if r.specFixtureKey != "" {
		l.specFixtureSeen[r.specFixtureKey] = true
	}
	if r.generated != nil {
		l.generated[r.generatedKey] = r.generated
	}
	if r.app != nil {
		l.apps[r.appKey] = r.app
	}
	if r.provider != nil {
		l.providers = append(l.providers, r.provider)
	}
	if r.platform != nil {
		l.platforms = append(l.platforms, r.platform)
	}
}

func loadOneFile(fsys fs.FS, path string) fileResult {
	var res fileResult
	fail := func(format string, args ...any) {
		res.errs = append(res.errs, fmt.Errorf(format, args...))
	}
	f, err := fsys.Open(path)
	if err != nil {
		fail("%s: %v", path, err)
		return res
	}
	data, err := io.ReadAll(io.LimitReader(f, maxFileBytes+1))
	_ = f.Close()
	if err != nil {
		fail("%s: %v", path, err)
		return res
	}
	if len(data) > maxFileBytes {
		fail("%s: is larger than %d bytes", path, maxFileBytes)
		return res
	}
	secrets := scanFile(path, data)
	res.errs = append(res.errs, secrets...)

	parts := strings.Split(path, "/")
	if parts[0] == "apps" && len(parts) >= 3 {
		res.appDir = parts[1]
	}
	kind := classify(parts)
	if kind == "" {
		fail("%s: not a catalog file (see catalog/connectors/README.md for the layout)", path)
		return res
	}
	if kind == "scan" {
		key := parts[1] + "/" + parts[3]
		res.providerDirK, res.providerDirV = key, path
		if len(parts) == 5 && parts[4] == "tools.yaml" {
			res.toolsOverlayKey = key
		} else if len(parts) >= 7 && parts[4] == "fixtures" && parts[5] == "spec" {
			res.specFixtureKey = key
		}
		return res
	}
	if !utf8.Valid(data) {
		fail("%s: is not UTF-8", path)
		return res
	}
	if len(secrets) > 0 {
		// The record is not decoded: a check of the value would quote it.
		if kind == "generated" {
			key := parts[1] + "/" + parts[3]
			res.providerDirK, res.providerDirV = key, path
			res.generatedKey, res.generatedSeen = key, true
		}
		return res
	}
	stem := strings.TrimSuffix(parts[len(parts)-1], ".yaml")
	switch kind {
	case "app":
		a, errs := parseApp(path, data)
		res.errs = append(res.errs, errs...)
		if a != nil {
			if a.ID != parts[1] {
				fail("%s: id %s must equal its directory name %s", path, a.ID, parts[1])
			}
			res.appKey, res.app = parts[1], a
		}
	case "provider":
		p, errs := parseProvider(path, data)
		res.errs = append(res.errs, errs...)
		if p != nil {
			if p.ID != stem {
				fail("%s: id %s must equal its file name %s", path, p.ID, stem)
			}
			if p.App != parts[1] {
				fail("%s: app %s must equal its directory name %s", path, p.App, parts[1])
			}
			res.provider = p
		}
	case "generated":
		key := parts[1] + "/" + parts[3]
		res.providerDirK, res.providerDirV = key, path
		res.generatedKey, res.generatedSeen = key, true
		g, errs := parseGenerated(path, data)
		res.errs = append(res.errs, errs...)
		if g != nil && len(errs) == 0 {
			res.generated = g
		}
	case "platform":
		p, errs := parsePlatform(path, data)
		res.errs = append(res.errs, errs...)
		if p != nil {
			if p.ID != stem {
				fail("%s: id %s must equal its file name %s", path, p.ID, stem)
			}
			res.platform = p
		}
	}
	return res
}

// classify names what a path under apps/ or platforms/ holds, or "" when it
// is not part of the layout. "scan" files are read only by the secret scan.
func classify(parts []string) string {
	n := len(parts)
	switch {
	case parts[0] == "platforms":
		if n == 2 && strings.HasSuffix(parts[1], ".yaml") {
			return "platform"
		}
	case n == 3 && parts[2] == "app.yaml":
		return "app"
	case n == 4 && parts[2] == "providers" && strings.HasSuffix(parts[3], ".yaml"):
		return "provider"
	case n == 5 && parts[2] == "providers" && parts[4] == GeneratedToolsFile:
		return "generated"
	case n == 5 && parts[2] == "providers" && parts[4] == "tools.yaml":
		return "scan"
	case n >= 6 && parts[2] == "providers" && (parts[4] == "fixtures" || parts[4] == "evals"):
		return "scan"
	}
	return ""
}

// assemble attaches providers and generated tools to their apps and
// reports what the layout leaves dangling.
func (l *loader) assemble() *Catalog {
	cat := &Catalog{Platforms: l.platforms}
	for _, dir := range l.appDirs {
		if l.apps[dir] == nil && !l.failedApp(dir) {
			l.fail("apps/%s: has no app.yaml", dir)
		}
	}
	for _, p := range l.providers {
		if a := l.apps[p.App]; a != nil {
			a.Providers = append(a.Providers, p)
			p.app = a
		}
	}
	for _, key := range sortedNames(l.providerDirs) {
		app, provider, _ := strings.Cut(key, "/")
		if a := l.apps[app]; a == nil || a.Provider(provider) == nil {
			if !l.failedProvider(app, provider) {
				l.fail("apps/%s/providers/%s: has no %s.yaml", app, provider, provider)
			}
		}
	}
	for _, p := range l.providers {
		key := p.App + "/" + p.ID
		p.loadedFromDir = true
		p.hasToolsOverlay = l.toolsOverlaySeen[key]
		p.hasSpecFixture = l.specFixtureSeen[key]
		g := l.generated[key]
		gpath := "apps/" + p.App + "/providers/" + p.ID + "/" + GeneratedToolsFile
		switch {
		case p.Tools.Generated != "" && g == nil:
			if !l.generatedSeen[p.App+"/"+p.ID] { // a file that failed to parse is reported already
				l.fail("%s: tools.generated names %s, which does not exist", p.path, gpath)
			}
		case p.Tools.Generated == "" && l.generatedSeen[p.App+"/"+p.ID]:
			l.fail("%s: exists, but %s's tools.generated does not name it", gpath, p.path)
		case g != nil:
			if spec := p.Upstream; spec == nil || spec.Spec == nil || spec.Spec.URL != g.Spec.URL || spec.Spec.SHA256 != g.Spec.SHA256 {
				l.fail("%s: spec sha256 %s (%s) does not equal %s's upstream.spec", gpath, g.Spec.SHA256, g.Spec.URL, p.path)
			}
			p.GeneratedTools, p.generatedPath = g.Tools, gpath
		}
	}
	for _, id := range sortedNames(l.apps) {
		a := l.apps[id]
		slices.SortFunc(a.Providers, func(x, y *Provider) int { return strings.Compare(x.ID, y.ID) })
		cat.Apps = append(cat.Apps, a)
	}
	slices.SortFunc(cat.Platforms, func(x, y *Platform) int { return strings.Compare(x.ID, y.ID) })
	return cat
}

// failedApp reports whether dir's app.yaml exists but failed to parse, so
// the problem is already reported.
func (l *loader) failedApp(dir string) bool {
	_, err := fs.Stat(l.fsys, "apps/"+dir+"/app.yaml")
	return err == nil
}

func (l *loader) failedProvider(app, provider string) bool {
	_, err := fs.Stat(l.fsys, "apps/"+app+"/providers/"+provider+".yaml")
	return err == nil
}

// LoadBundleFS validates records reconstituted from a compiled catalog bundle
// (which omits source-tree tools.yaml overlays and fixtures/spec/ files).
func LoadBundleFS(fsys fs.FS) (*Catalog, error) {
	cat, err := LoadDir(fsys)
	if err != nil {
		return nil, err
	}
	for _, app := range cat.Apps {
		for _, p := range app.Providers {
			p.loadedFromDir = false
		}
	}
	return cat, nil
}
