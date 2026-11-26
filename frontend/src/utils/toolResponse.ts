/**
 * Parse the backend's tool-response payload for display.
 *
 * A tool response is the JSON string `{"exit_code": N, "stdout": "…",
 * "stderr": "…"}` (agent_loop.execute_tool). Rows saved before 2026-11-05 were
 * cut at tool_stdout_max_length with "..." appended — which usually cuts
 * *inside* the stdout string and breaks JSON.parse, so they still need this
 * recovery. The recovery path scans the fields
 * sequentially in their fixed emit order (exit_code → stdout → stderr), so a
 * `"stderr":` appearing *inside* stdout's content (escaped there as
 * `\"stderr\"`) can never be mistaken for the real field.
 */

export interface ParsedToolResponse {
  /** True when the {exit_code, stdout, stderr} shell was recognized. */
  parsed: boolean;
  exitCode?: number;
  stdout: string;
  stderr: string;
  /** Original payload — what the fallback UI shows when parsed is false. */
  raw: string;
}

const ESCAPES: Record<string, string> = {
  n: '\n', t: '\t', r: '\r', b: '\b', f: '\f', '"': '"', '\\': '\\', '/': '/',
};

/**
 * Read a JSON string value starting right after its opening quote. Tolerates
 * truncation: an unterminated string yields whatever content was there.
 */
function scanJsonString(text: string, start: number): { value: string; end: number; closed: boolean } {
  let out = '';
  let i = start;
  while (i < text.length) {
    const c = text[i];
    if (c === '"') return { value: out, end: i, closed: true };
    if (c === '\\') {
      const n = text[i + 1];
      if (n === undefined) break;
      if (n === 'u') {
        const hex = text.slice(i + 2, i + 6);
        if (/^[0-9a-fA-F]{4}$/.test(hex)) {
          out += String.fromCharCode(parseInt(hex, 16));
          i += 6;
          continue;
        }
      }
      out += ESCAPES[n] ?? n;
      i += 2;
      continue;
    }
    out += c;
    i += 1;
  }
  return { value: out, end: i, closed: false };
}

export function parseToolResponse(raw: string): ParsedToolResponse {
  try {
    const obj = JSON.parse(raw);
    if (obj && typeof obj === 'object' && !Array.isArray(obj)
      && ('stdout' in obj || 'stderr' in obj || 'exit_code' in obj)) {
      return {
        parsed: true,
        exitCode: typeof obj.exit_code === 'number' ? obj.exit_code : undefined,
        stdout: typeof obj.stdout === 'string' ? obj.stdout : '',
        stderr: typeof obj.stderr === 'string' ? obj.stderr : '',
        raw,
      };
    }
    return { parsed: false, stdout: '', stderr: '', raw };
  } catch { /* truncated or not JSON — recover below */ }

  // Sequential recovery in the backend's fixed field order.
  const head = /^\s*\{\s*"exit_code"\s*:\s*(-?\d+)\s*,\s*"stdout"\s*:\s*"/.exec(raw);
  if (head) {
    const stdout = scanJsonString(raw, head[0].length);
    let stderr = '';
    if (stdout.closed) {
      const between = /^\s*,\s*"stderr"\s*:\s*"/.exec(raw.slice(stdout.end + 1));
      if (between) stderr = scanJsonString(raw, stdout.end + 1 + between[0].length).value;
    }
    return { parsed: true, exitCode: parseInt(head[1], 10), stdout: stdout.value, stderr, raw };
  }

  // Unknown shell but a stdout field exists somewhere (odd legacy rows) —
  // best effort, mirroring the old sources.ts fallback.
  const loose = /"stdout"\s*:\s*"/.exec(raw);
  if (loose) {
    return {
      parsed: true,
      exitCode: undefined,
      stdout: scanJsonString(raw, loose.index + loose[0].length).value,
      stderr: '',
      raw,
    };
  }
  return { parsed: false, stdout: '', stderr: '', raw };
}
