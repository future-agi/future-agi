// The dry run's check: does each target and route of a flow exist in the code? It reads source files only.
import { existsSync, readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import type { Target } from './target';

export type Finding = { state: 'found'; at: string } | { state: 'made' | 'unchecked' | 'missing'; at: string };
export interface SourceRoots { repo: string; console?: string; studio?: string }

const CODE = /\.(?:[cm]?[jt]sx?|html)$/;
const TESTS = /(?:\.test\.|\.spec\.|__tests__|testkit|\/e2e\/)/;

export class SourceCheck {
  private texts = new Map<string, string[]>();
  private trees = new Map<string, string[]>();
  private roots: SourceRoots;

  constructor(roots: SourceRoots) { this.roots = roots; }

  private read(path: string): string[] {
    let lines = this.texts.get(path);
    if (!lines) { lines = existsSync(path) ? readFileSync(path, 'utf8').split('\n') : []; this.texts.set(path, lines); }
    return lines;
  }

  private tree(root: string): string[] {
    let files = this.trees.get(root);
    if (!files) {
      const visit = (folder: string): string[] => readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
        const path = join(folder, entry.name);
        if (entry.isDirectory()) return entry.name === 'node_modules' || entry.name === 'dist' ? [] : visit(path);
        return CODE.test(entry.name) && !TESTS.test(path) ? [path] : [];
      });
      files = visit(root).sort();
      this.trees.set(root, files);
    }
    return files;
  }

  // The whole string or the whole text of an element, never a longer sentence that contains it. A comment that
  // mentions a button is no button, and a class name is no test id, also beside one.
  private line(path: string, target: Target): number {
    const escaped = target.name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    const whole = new RegExp(target.by === 'testId' ? `test-?id[\\w-]*["']?\\s*(?:[=:]|\\?\\?)[^"'\`<>]*["'\`]${escaped}["'\`]`
      : target.starts ? `(?:["'\`>]|^\\s*)${escaped}` : `["'\`>]${escaped}["'\`<]|^\\s*${escaped}\\s*$`, target.by === 'testId' ? 'i' : '');
    return this.read(path).findIndex((line) => (target.source !== undefined ? line.includes(target.source) : whole.test(line))
      && (!CODE.test(path) || !/^\s*(?:\/\/|\*|\/\*|\{\/\*)/.test(line))) + 1;
  }

  target(target: Target): Finding {
    if (target.within) {
      const outer = this.target(target.within);
      if (outer.state === 'missing') return outer;
    }
    if (target.surface === 'outside') return { state: 'unchecked', at: 'a page of another company' };
    if (target.source === '') return { state: 'made', at: 'made by the flow or the account' };
    const words = target.source ?? target.name;
    if (target.surface === 'console' || target.surface === 'studio') {
      const root = this.roots[target.surface];
      if (!root) return { state: 'unchecked', at: `set DEMO_${target.surface.toUpperCase()}_SRC to check it` };
      if (!existsSync(root)) return { state: 'missing', at: `DEMO_${target.surface.toUpperCase()}_SRC is not a folder` };
      for (const path of this.tree(root)) {
        const line = this.line(path, target);
        if (line) return { state: 'found', at: `${target.surface}: ${relative(root, path)}:${line}` };
      }
      return { state: 'missing', at: `"${words}" is nowhere in the ${target.surface} source` };
    }
    const file = target.surface === 'app' ? join('frontend/src', target.file!) : target.file!;
    const path = join(this.roots.repo, file);
    if (!existsSync(path)) return { state: 'missing', at: `${file} does not exist` };
    const line = this.line(path, target);
    return line ? { state: 'found', at: `${file}:${line}` } : { state: 'missing', at: `"${words}" is not in ${file}` };
  }

  /** Every fixed part of the address must be registered in a route table. */
  route(route: string): Finding {
    const path = route.split(/[?#]/)[0];
    const tables = ['frontend/src/routes/sections', 'frontend/src/routes/paths.js', 'frontend/src/sections/omega/hub/routes.js']
      .map((entry) => join(this.roots.repo, entry)).filter(existsSync)
      .flatMap((entry) => (CODE.test(entry) ? [entry] : this.tree(entry)));
    if (!tables.length) return { state: 'missing', at: 'no route table in frontend/src/routes' };
    let at = '';
    // What follows the Console's own address is a page of the framed Console, whose table is in its source.
    const [, own, framed] = path.match(/^(\/dashboard\/console)(\/.+)$/) ?? [null, path, ''];
    for (const part of own!.split('/').filter((word) => word && !/^[:<]/.test(word))) {
      const registered = new RegExp(`\\bpath: ["'\`][^"'\`]*(?<![\\w-])${part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?![\\w-])`);
      const constant = new RegExp(`(?:["'\`/}])/${part}(?![\\w-])`);
      const hit = tables.map((table) => ({ table, line: this.read(table).findIndex((line) => registered.test(line) || (table.endsWith('paths.js') && constant.test(line))) + 1 }))
        .find((one) => one.line > 0);
      if (!hit) return { state: 'missing', at: `"${part}" is in no route table` };
      at = `${relative(this.roots.repo, hit.table)}:${hit.line}`;
    }
    if (framed) return this.target({ surface: 'console', by: 'text', name: framed });
    return { state: 'found', at };
  }
}
