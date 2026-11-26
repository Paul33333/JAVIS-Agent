import { describe, expect, it } from 'vitest';
import { buildFileResolver, normalizeRef, resultFiles, withTaskFiles } from './fileRefs';

describe('normalizeRef', () => {
  it('reduces every spelling of a workspace path to the relative key', () => {
    expect(normalizeRef('/home/user/outputs/a.md')).toBe('outputs/a.md');
    expect(normalizeRef('./outputs/a.md')).toBe('outputs/a.md');
    expect(normalizeRef('file:///home/user/outputs/a.md')).toBe('outputs/a.md');
    expect(normalizeRef('outputs/a.md#L3')).toBe('outputs/a.md');
    expect(normalizeRef('outputs/%E6%8A%A5%E5%91%8A.md')).toBe('outputs/报告.md');
  });
});

describe('buildFileResolver', () => {
  const oss = { 'outputs/report.md': 'https://oss/report.md', 'upload/data.csv': 'https://oss/data.csv' };
  const manifest = { 'src/config.py': [1, 2], 'repo/config.py': [1, 2], 'notes/todo.txt': [1, 2] };

  it('returns null when nothing is known to exist', () => {
    expect(buildFileResolver(undefined, {}, undefined, 'c1')).toBeNull();
  });

  it('resolves exact paths against OSS files first', () => {
    const r = buildFileResolver(undefined, oss, manifest, 'c1')!;
    expect(r('/home/user/outputs/report.md')).toEqual({ path: 'outputs/report.md', url: 'https://oss/report.md' });
  });

  it('serves snapshot-only files through /workspace-file', () => {
    const r = buildFileResolver(undefined, oss, manifest, 'c1')!;
    expect(r('notes/todo.txt')).toEqual({
      path: 'notes/todo.txt',
      url: '/api/workspace-file/c1?path=notes%2Ftodo.txt',
    });
  });

  it('never guesses: unknown paths and code-like spans stay plain', () => {
    const r = buildFileResolver(undefined, oss, manifest, 'c1')!;
    expect(r('torch.mm')).toBeNull();
    expect(r('outputs/missing.md')).toBeNull();
  });

  it('resolves a bare filename only against OSS files and only when unique', () => {
    const r = buildFileResolver(undefined, oss, manifest, 'c1')!;
    expect(r('report.md')?.url).toBe('https://oss/report.md');
    // config.py exists twice in the manifest — and manifest files never match bare names.
    expect(r('config.py')).toBeNull();
    expect(r('todo.txt')).toBeNull();
    const dup = buildFileResolver({ 'outputs/b/report.md': 'https://oss/b.md' }, oss, undefined, 'c1')!;
    expect(dup('report.md')).toBeNull();
  });

  it('ignores empty-URL label entries (user attachment chips)', () => {
    const r = buildFileResolver({ 'upload/x.png': '' }, {}, undefined, 'c1');
    expect(r).toBeNull();
  });

  it('needs a conversation id to serve manifest files', () => {
    const r = buildFileResolver(undefined, {}, manifest, null)!;
    expect(r('notes/todo.txt')).toBeNull();
  });
});

describe('resultFiles', () => {
  it('drops this turn\'s uploads and keeps everything else', () => {
    expect(resultFiles({
      'upload/data.csv': 'https://oss/1_data.csv',
      'outputs/report.md': 'https://oss/report.md',
      'outputs/upload/x.png': 'https://oss/x.png',
      'uploads.txt': 'https://oss/uploads.txt',
    })).toEqual({
      'outputs/report.md': 'https://oss/report.md',
      'outputs/upload/x.png': 'https://oss/x.png',
      'uploads.txt': 'https://oss/uploads.txt',
    });
  });

  it('tolerates a missing map', () => {
    expect(resultFiles(undefined)).toEqual({});
  });
});

describe('withTaskFiles (javis.md §P3.19)', () => {
  const base = buildFileResolver({}, {}, { 'outputs/mine.md': [1, 1] }, 'main');
  const lookup = (id: string, path: string) => (id === 'aafc274d' && path === 'outputs/r.html' ? 'taskconv' : null);
  const r = withTaskFiles(base, lookup);
  it("opens a task's file from the task's own conversation", () => {
    expect(r('tasks/aafc274d/outputs/r.html')).toEqual({
      path: 'outputs/r.html', url: '/api/workspace-file/taskconv?path=outputs%2Fr.html' });
    expect(r('/home/user/tasks/aafc274d/outputs/r.html')?.url).toContain('/taskconv?');
  });
  it('falls through for unknown files and the main line\'s own', () => {
    expect(r('tasks/aafc274d/outputs/other.html')).toBeNull();
    expect(r('tasks/ffffffff/outputs/r.html')).toBeNull();
    expect(r('outputs/mine.md')?.url).toBe('/api/workspace-file/main?path=outputs%2Fmine.md');
    expect(withTaskFiles(null, lookup)('outputs/mine.md')).toBeNull();
  });
});
