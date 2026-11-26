import { describe, expect, it } from 'vitest';
import { draftDirs, pickableSkills, type Skill } from './skillStore';

const sk = (name: string, extra: Partial<Skill> = {}): Skill => ({
  id: name, ref: name, name, description: '', source: 'user', origin: 'created', project_id: null,
  enabled: true, size: 0, file_count: 1, version: 1, created_at: null, updated_at: null, path: '', ...extra,
});

describe('skill drafts and picks', () => {
  it('finds draft dirs only where a SKILL.md was written', () => {
    expect(draftDirs({
      'outputs/skills/b/SKILL.md': 'u', 'outputs/skills/b/scripts/x.py': 'u',
      'outputs/skills/a/SKILL.md': 'u', 'outputs/skills/c/notes.md': 'u',
      'outputs/skills/d/SKILL.md': '', 'outputs/report.md': 'u', 'upload/SKILL.md': '',
    })).toEqual(['a', 'b']);
    expect(draftDirs({})).toEqual([]);
  });

  it('lists switched-on skills first and never a shadowed built-in', () => {
    const out = pickableSkills(
      [sk('zeta', { source: 'builtin' }), sk('alpha', { source: 'builtin', shadowed: true })],
      [sk('alpha'), sk('off', { enabled: false })],
    );
    expect(out.map(s => `${s.source}:${s.name}`)).toEqual(['user:alpha', 'builtin:zeta', 'user:off']);
  });
});
