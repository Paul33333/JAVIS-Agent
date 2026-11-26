/**
 * The colour of the sky by the hour: the product's one large colour
 * (docs/architecture/design.md). The home band lays a whole day out from left
 * to right; the sign-in page paints the hour it is now.
 */

export type Rgb = [number, number, number];
/** Zenith and horizon. */
export interface Sky { top: Rgb; low: Rgb }

const hex = (s: string): Rgb => [1, 3, 5].map(i => parseInt(s.slice(i, i + 2), 16)) as Rgb;
const sky = (top: string, low: string): Sky => ({ top: hex(top), low: hex(low) });

const NIGHT = sky('#0b1122', '#161f3a');
const VIOLET = sky('#262a58', '#6a5086');
const ROSE = sky('#555b96', '#d58b88');
const PEACH = sky('#86a0ca', '#f3c49c');
const PALE = sky('#9dc0e4', '#e6e6dc');
const NOON = sky('#5a98da', '#b4d6f2');
const GOLD = sky('#88acd6', '#f0d8a6');
const ORANGE = sky('#667cb4', '#efa36c');
const DUSK = sky('#474a88', '#d67e74');
const VIOLET2 = sky('#222658', '#694a7c');

/** Sunrise and sunset in local hours — a seasonal curve at a mid latitude,
    not an almanac: the band needs the winter to look like winter. */
export function sunTimes(date: Date): { rise: number; set: number } {
  const start = new Date(date.getFullYear(), 0, 1).getTime();
  const day = (date.getTime() - start) / 86_400_000;
  const swing = Math.cos((2 * Math.PI * (day + 10)) / 365.25);
  return { rise: 6.05 + 0.95 * swing, set: 18.15 - 1.05 * swing };
}

function keyframes({ rise, set }: { rise: number; set: number }): [number, Sky][] {
  return [
    [0, NIGHT], [rise - 1.7, NIGHT], [rise - 0.75, VIOLET], [rise - 0.15, ROSE], [rise + 0.5, PEACH],
    [rise + 1.8, PALE], [(rise + set) / 2, NOON], [set - 1.9, PALE], [set - 0.9, GOLD], [set - 0.2, ORANGE],
    [set + 0.35, DUSK], [set + 0.95, VIOLET2], [set + 2.1, NIGHT], [24, NIGHT],
  ];
}

const mix = (a: Rgb, b: Rgb, t: number): Rgb => [0, 1, 2].map(i => Math.round(a[i] + (b[i] - a[i]) * t)) as Rgb;

export function skyAt(hour: number, sun: { rise: number; set: number }): Sky {
  const h = ((hour % 24) + 24) % 24;
  const k = keyframes(sun);
  for (let i = 1; i < k.length; i++) {
    const [h1, b] = k[i];
    if (h > h1) continue;
    const [h0, a] = k[i - 1];
    const t = h1 === h0 ? 0 : (h - h0) / (h1 - h0);
    return { top: mix(a.top, b.top, t), low: mix(a.low, b.low, t) };
  }
  return NIGHT;
}

export const css = (c: Rgb) => `rgb(${c[0]} ${c[1]} ${c[2]})`;

export function hourOf(d: Date): number {
  return d.getHours() + d.getMinutes() / 60 + d.getSeconds() / 3600;
}

/** Where the sun (by day) or the moon (by night) stands: `x` along the day
    0..1, `y` its height 0 (horizon) .. 1 (highest). */
export function bodyAt(hour: number, sun: { rise: number; set: number }): { body: 'sun' | 'moon'; x: number; y: number } {
  const x = hour / 24;
  if (hour >= sun.rise && hour <= sun.set) {
    return { body: 'sun', x, y: Math.sin((Math.PI * (hour - sun.rise)) / (sun.set - sun.rise)) };
  }
  const night = 24 - (sun.set - sun.rise);
  const since = hour > sun.set ? hour - sun.set : hour + 24 - sun.set;
  return { body: 'moon', x, y: 0.75 * Math.sin((Math.PI * since) / night) };
}

/** Rec. 709 luma of a colour, 0..255. */
export const luma = (c: Rgb) => 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];

/** Text on the sky: the one of the two that reads better there. */
export const DARK_INK: Rgb = [16, 26, 46];
export function inkOn(c: Rgb): 'dark' | 'light' {
  return contrast(DARK_INK, c) >= contrast([255, 255, 255], c) ? 'dark' : 'light';
}

/** WCAG contrast ratio. */
export function contrast(a: Rgb, b: Rgb): number {
  const l = (c: Rgb) => {
    const [r, g, bl] = c.map(v => { const s = v / 255; return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4; });
    return 0.2126 * r + 0.7152 * g + 0.0722 * bl;
  };
  const [hi, lo] = [l(a), l(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

/** How dark the sky is, for the stars: 1 at night, 0 once the dawn has colour. */
export function starlight({ top }: Sky): number {
  return Math.max(0, Math.min(1, (64 - luma(top)) / 40));
}

/** The light on the horizon around sunrise (east, left) and sunset (west,
    right): where along it, and how strong, 0..1. */
export function horizonLight(hour: number, sun: { rise: number; set: number }): { x: number; strength: number } {
  const rising = hour < (sun.rise + sun.set) / 2;
  const away = hour - (rising ? sun.rise : sun.set);
  return { x: rising ? 0.2 : 0.62, strength: Math.exp(-((away / 0.8) ** 2)) };
}

export function greeting(hour: number): string {
  if (hour < 5) return '夜深了';
  if (hour < 11) return '早上好';
  if (hour < 13.5) return '中午好';
  if (hour < 18) return '下午好';
  return '晚上好';
}
