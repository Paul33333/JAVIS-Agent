import { describe, expect, it } from 'vitest';
import { FEEDBACK_LABEL, nextFeedback } from './JavisNoticeRating';

describe('notice rating (javis.md §P3.24)', () => {
  it('a click sets a rating, the same click again clears it', () => {
    expect(nextFeedback(null, 'useful')).toBe('useful');
    expect(nextFeedback('useful', 'unwanted')).toBe('unwanted');
    expect(nextFeedback('unwanted', 'unwanted')).toBeNull();
    expect(nextFeedback(undefined, 'unwanted')).toBe('unwanted');
  });

  it('labels match what Javis is told', () => {
    // javis._FEEDBACK_LABEL renders the same words in the turn context.
    expect(FEEDBACK_LABEL).toEqual({ useful: '有用', unwanted: '不必打扰' });
  });
});
