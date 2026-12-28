// What a flow points at. A target carries the words or test id it is found by and the source file they come
// from, so the dry run can check every selector against the code without a browser or a stack.

/** app: this repository's frontend/src. repo: a path from the repository root. console and studio: the pages
 *  framed inside the app, which are built from their own source. outside: a page of another company. */
export type Surface = 'app' | 'repo' | 'console' | 'studio' | 'outside';
export type Role = 'button' | 'link' | 'tab' | 'heading' | 'textbox' | 'combobox' | 'radio' | 'menuitem' | 'option' | 'checkbox' | 'dialog' | 'region';

export interface Target {
  surface: Surface;
  by: 'role' | 'label' | 'placeholder' | 'text' | 'testId' | 'css';
  role?: Role;
  name: string;
  /** File the name is written in; the framed pages are searched as a whole. */
  file?: string;
  /** What to look for in the source when the page builds the name, such as `tab-${key}`. */
  source?: string;
  /** Match the start of the name: a count or a badge follows it on the page. */
  starts?: boolean;
  nth?: number;
  within?: Target;
}

export type Options = Pick<Target, 'source' | 'starts' | 'nth' | 'within'>;

function surface(name: Surface) {
  const role = (kind: Role) => (file: string, words: string, options: Options = {}): Target =>
    ({ surface: name, by: 'role', role: kind, name: words, file, ...options });
  const by = (kind: Exclude<Target['by'], 'role'>) => (file: string, words: string, options: Options = {}): Target =>
    ({ surface: name, by: kind, name: words, file, ...options });
  return {
    button: role('button'), link: role('link'), tab: role('tab'), heading: role('heading'), textbox: role('textbox'),
    combobox: role('combobox'), radio: role('radio'), menuitem: role('menuitem'), option: role('option'),
    checkbox: role('checkbox'), dialog: role('dialog'), region: role('region'),
    label: by('label'), placeholder: by('placeholder'), text: by('text'), testId: by('testId'), css: by('css'),
  };
}

export const app = surface('app');
/** Words written elsewhere in this repository, such as a page that the API answers. */
export const repo = surface('repo');

// The framed pages name no file here: their source is another checkout, given by DEMO_CONSOLE_SRC or DEMO_STUDIO_SRC.
function framed(name: 'console' | 'studio') {
  const make = (by: Target['by'], role?: Role) => (words: string, options: Options = {}): Target =>
    ({ surface: name, by, ...(role ? { role } : {}), name: words, ...options });
  return {
    button: make('role', 'button'), link: make('role', 'link'), tab: make('role', 'tab'), heading: make('role', 'heading'),
    label: make('label'), text: make('text'), testId: make('testId'), css: make('css'),
  };
}
export const consolePage = framed('console');
export const studioPage = framed('studio');

/** The line under a chat whose newest run has ended. The buttons of an answer say nothing about that: earlier answers
 *  have theirs while an agent works, and the newest one has none of its own. */
export const FINISHED = consolePage.testId('fx-run-line');
export const ANSWER = consolePage.testId('assistant-answer', { nth: -1 });

/** Text that the flow itself typed or created, or that depends on the account: nothing in the code to check. */
export const made = (name: string, options: Options & { by?: Target['by']; role?: Role } = {}): Target =>
  ({ surface: 'app', by: options.role ? 'role' : 'text', name, source: '', ...options });
export const madeInConsole = (name: string, options: Options = {}): Target => ({ surface: 'console', by: 'text', name, source: '', ...options });
/** A control on another company's page (payment, sign-in). It can only be proven by a real take. */
export const outside = (by: Target['by'], name: string, options: Options & { role?: Role } = {}): Target => ({ surface: 'outside', by, name, ...options });

export const FRAME_TITLES = { console: 'Omega Console', studio: 'Omega Studio' } as const;

export function describe(target: Target): string {
  const what = target.by === 'role' ? target.role : target.by === 'testId' ? 'test id' : target.by;
  return `${what} "${target.name}"${target.within ? ` in ${describe(target.within)}` : ''}`;
}
