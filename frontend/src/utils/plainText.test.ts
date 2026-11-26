import { describe, expect, it } from 'vitest';
import { errorText } from './plainText';

describe('errorText', () => {
  it('drops the backend prefix the row already draws as an icon', () => {
    expect(errorText('\n\n⚠️ Error: 模型还没配置')).toBe('模型还没配置');
    expect(errorText('\n\n⚠️ 已停止生成')).toBe('已停止生成');
    expect(errorText('⚠ 500')).toBe('500');
  });
  it('leaves other text alone', () => {
    expect(errorText('本轮执行失败')).toBe('本轮执行失败');
    expect(errorText('Errors: 3')).toBe('Errors: 3');
  });
});
