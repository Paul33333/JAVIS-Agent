import { describe, expect, it } from 'vitest';
import { parseJavisSender } from './javisSender';

describe('parseJavisSender', () => {
  it('reads the head and drops it from the text', () => {
    expect(parseJavisSender('[来自 Javis · 主人发起]\n调研 X')).toEqual(
      { sender: 'typed', label: '来自 Javis · 主人发起', text: '调研 X' });
    expect(parseJavisSender('[来自 Javis · 事件触发]\na\nb')).toEqual(
      { sender: 'event', label: '来自 Javis · 事件触发', text: 'a\nb' });
  });
  it('knows a task carried on by the host', () => {
    expect(parseJavisSender('[来自 Javis · 继续原任务]\n上一轮没有做完')?.sender).toBe('retry');
  });
  it('leaves any other message alone', () => {
    expect(parseJavisSender('调研 X')).toBeNull();
    expect(parseJavisSender('见 [来自 Javis · 主人发起]\n')).toBeNull();
    expect(parseJavisSender('[来自 Javis · 别的]\nx')).toBeNull();
  });
});
