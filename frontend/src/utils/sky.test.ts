import { describe, expect, it } from 'vitest';
import { bodyAt, contrast, DARK_INK, greeting, horizonLight, inkOn, skyAt, starlight, sunTimes, type Rgb } from './sky';

const lum = (c: number[]) => 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];

describe('sky', () => {
  it('winter days are shorter than summer days', () => {
    const w = sunTimes(new Date(2026, 11, 22)), s = sunTimes(new Date(2026, 5, 21));
    expect(w.set - w.rise).toBeLessThan(11);
    expect(s.set - s.rise).toBeGreaterThan(13);
  });
  it('the ends of the day stay dark enough for white text, all year', () => {
    for (let m = 0; m < 12; m++) {
      const sun = sunTimes(new Date(2026, m, 15));
      for (const h of [0, 1, 2, 3, 22, 23, 23.9]) {
        expect(lum(skyAt(h, sun).low)).toBeLessThan(60);
      }
    }
  });
  it('is bright at noon and defined at every minute', () => {
    const sun = sunTimes(new Date(2026, 10, 24));
    expect(lum(skyAt(12, sun).low)).toBeGreaterThan(150);
    for (let h = 0; h <= 24; h += 1 / 60) for (const v of skyAt(h, sun).top) expect(Number.isFinite(v)).toBe(true);
  });
  it('the sun by day, the moon by night, both above the horizon', () => {
    const sun = sunTimes(new Date(2026, 10, 24));
    expect(bodyAt(12, sun).body).toBe('sun');
    expect(bodyAt(2, sun).body).toBe('moon');
    for (let h = 0; h < 24; h += 0.25) expect(bodyAt(h, sun).y).toBeGreaterThanOrEqual(0);
  });
  it('stars are out at night and gone by sunrise; the horizon is lit at both ends of the day only', () => {
    for (const month of [0, 5, 10]) {
      const sun = sunTimes(new Date(2026, month, 24));
      expect(starlight(skyAt(1, sun))).toBe(1);
      expect(starlight(skyAt(sun.rise - 0.1, sun))).toBe(0);
      expect(starlight(skyAt(12, sun))).toBe(0);
      expect(horizonLight(sun.rise, sun)).toEqual({ x: 0.2, strength: 1 });
      expect(horizonLight(sun.set, sun).strength).toBe(1);
      for (const h of [1, 12, 23.5]) expect(horizonLight(h, sun).strength).toBeLessThan(0.01);
    }
  });
  it('the sign-in clock reads at every minute of the year', () => {
    for (let m = 0; m < 12; m++) {
      const sun = sunTimes(new Date(2026, m, 15));
      for (let h = 0; h < 24; h += 1 / 12) {
        const { top, low } = skyAt(h, sun);
        const behind = low.map((v, i) => top[i] + (v - top[i]) * 0.85) as Rgb;
        const ink: Rgb = inkOn(behind) === 'dark' ? DARK_INK : [255, 255, 255];
        expect(contrast(ink, behind)).toBeGreaterThan(4);
      }
    }
  });
  it('greets by the hour', () => {
    expect([2, 9, 12, 15, 21].map(greeting)).toEqual(['夜深了', '早上好', '中午好', '下午好', '晚上好']);
  });
});
