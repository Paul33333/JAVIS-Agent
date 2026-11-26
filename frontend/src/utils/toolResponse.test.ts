import { describe, expect, it } from 'vitest';
import { parseToolResponse } from './toolResponse';

const shell = (exit: number, stdout: string, stderr: string) =>
  JSON.stringify({ exit_code: exit, stdout, stderr });

describe('parseToolResponse', () => {
  it('parses a complete response', () => {
    const r = parseToolResponse(shell(0, 'hello\nworld', ''));
    expect(r).toMatchObject({ parsed: true, exitCode: 0, stdout: 'hello\nworld', stderr: '' });
  });

  it('recovers stdout from a response truncated mid-string', () => {
    // Rows saved before 2026-11-05 were cut at tool_stdout_max_length + "...".
    const full = shell(0, 'line1\nline2\n' + 'x'.repeat(50), 'warn');
    const r = parseToolResponse(full.slice(0, 40) + '...');
    expect(r.parsed).toBe(true);
    expect(r.exitCode).toBe(0);
    expect(r.stdout.startsWith('line1\nline2\n')).toBe(true);
    expect(r.stderr).toBe('');
  });

  it('recovers a truncated stderr after a complete stdout', () => {
    const full = shell(1, 'out', 'Traceback: something went wrong');
    const r = parseToolResponse(full.slice(0, full.length - 10));
    expect(r).toMatchObject({ parsed: true, exitCode: 1, stdout: 'out' });
    expect(r.stderr.startsWith('Traceback')).toBe(true);
  });

  it('never mistakes an escaped "stderr" inside stdout for the real field', () => {
    const stdout = 'config: {"stderr": "fake"} and more text';
    const full = shell(0, stdout, 'real');
    // Truncate inside stdout, after the embedded fake field.
    const cut = full.indexOf('and more') + 3;
    const r = parseToolResponse(full.slice(0, cut));
    expect(r.stdout).toContain('{"stderr": "fake"}');
    expect(r.stderr).toBe('');
  });

  it('decodes JSON escapes including \\u sequences', () => {
    // Truncated mid-stdout, so JSON.parse fails and the scanner decodes.
    const raw = String.raw`{"exit_code": 0, "stdout": "tab\there \"q\" 中文 and mo` + '...';
    const r = parseToolResponse(raw);
    expect(r.stdout).toBe('tab\there "q" 中文 and mo...');
  });

  it('reports non-shell payloads as unparsed', () => {
    expect(parseToolResponse('plain text').parsed).toBe(false);
    expect(parseToolResponse('[1,2]').parsed).toBe(false);
    expect(parseToolResponse('{"a": 1}').parsed).toBe(false);
  });

  it('falls back to a loose stdout field for odd legacy rows', () => {
    const r = parseToolResponse('{"weird": 1, "stdout": "legacy out');
    expect(r).toMatchObject({ parsed: true, exitCode: undefined, stdout: 'legacy out' });
  });
});
