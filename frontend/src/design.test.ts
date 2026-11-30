/**
 * The colour rules of docs/architecture/design.md, held by a test: a class is
 * a role (`text-ink2`, `bg-warn-wash`), written once. No `dark:` twins, no raw
 * palette colours — both came back by habit before and cost 1,761 edits.
 */
import { describe, expect, it } from 'vitest';

const sources = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>;
const PALETTE = /\b(?:bg|text|border|ring|from|to|via|fill|stroke|divide|placeholder)-(?:stone|gray|slate|zinc|neutral|indigo|violet|purple|fuchsia|pink|cyan|sky|blue|teal|emerald|green|lime|amber|yellow|orange|red|rose)-\d{2,3}\b/;

describe('design roles', () => {
  it('no component uses a palette colour or a dark: twin', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(60);
    const bad: string[] = [];
    for (const [file, text] of Object.entries(sources)) {
      text.split('\n').forEach((line, i) => {
        if (PALETTE.test(line) || /(?:^|[\s"'`])dark:[a-z]/.test(line)) bad.push(`${file}:${i + 1} ${line.trim().slice(0, 100)}`);
      });
    }
    expect(bad).toEqual([]);
  });

  const find = (re: RegExp, allowed: (hit: string, file: string) => boolean) => {
    const bad: string[] = [];
    for (const [file, text] of Object.entries(sources)) {
      for (const m of text.matchAll(re)) if (!allowed(m[0].trim(), file)) bad.push(`${file} ${m[0].trim()}`);
    }
    return bad;
  };

  // A utility already outranks a part (`.btn`, `.field` are @layer components).
  // Only an element selector, or another utility in the same class list, needs `!`.
  const IMPORTANT = new Set(['MarkdownContent.tsx !m-0', 'TurnOutline.tsx !text-accent', 'ProjectPage.tsx !border-accent',
    'ProjectPage.tsx hover:!text-bad', 'ChatPage.tsx xl:!bg-white/15', 'ChatPage.tsx xl:!text-white']);
  it('no `!` where the cascade already decides', () => {
    expect(find(/(?<=[\s"'`])(?:[a-z-]+:)?!-?[a-z]+(?:-[\w.%/[\]-]+)+(?=[\s"'`])/g,
                (hit, file) => IMPORTANT.has(`${file.split('/').pop()} ${hit}`))).toEqual([]);
  });

  // Words (design.md rule 13): the agent is Javis, a sub-agent is 子代理, the
  // owner is 你. "Agent" survives only in the name of the Agent Skills format.
  it('the interface names things one way', () => {
    const tsSources = import.meta.glob(['./**/*.ts', '!./**/*.test.ts'], { query: '?raw', import: 'default', eager: true }) as Record<string, string>;
    const bad: string[] = [];
    for (const [file, text] of Object.entries({ ...sources, ...tsSources })) {
      text.split('\n').forEach((line, i) => {
        const cjk = /[一-龥]/.test(line);
        if ((cjk && /\bAgent\b(?! Skills)/.test(line)) || /子智能体|您/.test(line)) bad.push(`${file}:${i + 1} ${line.trim().slice(0, 100)}`);
      });
    }
    expect(bad).toEqual([]);
  });

  // `solid` is ink itself, so ink text on it vanishes: the sub-agent step's
  // command box (bg-solid, text-ink) was invisible in both themes for a week
  // after the redesign. Whatever sets `bg-solid` says its text is `onsolid`,
  // on the same line; only the switch track has no text.
  it('bg-solid always comes with text-onsolid', () => {
    const NO_TEXT = new Set(['Switch.tsx']);
    const bad: string[] = [];
    for (const [file, text] of Object.entries(sources)) {
      if (NO_TEXT.has(file.split('/').pop()!)) continue;
      text.split('\n').forEach((line, i) => {
        if (/(?<![\w:-])bg-solid(?![\w-])/.test(line) && !/(?<![\w:-])text-onsolid\b/.test(line)) {
          bad.push(`${file}:${i + 1} ${line.trim().slice(0, 100)}`);
        }
      });
    }
    expect(bad).toEqual([]);
  });

  it('type and radius keep to their scales', () => {
    const sizes = new Set([10, 11, 13, 14, 15, 22, 26, 32, 88]);
    expect(find(/text-\[[\d.]+px\]/g, hit => sizes.has(Number(hit.slice(6, -3))))).toEqual([]);
    expect(find(/rounded(?:-[a-z]+)?-3xl/g, () => false)).toEqual([]);
  });
});
