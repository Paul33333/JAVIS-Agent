/**
 * Sign in / register: the sky of this very minute, and the time. Nothing to
 * sell — whoever is here knows what it is. No sun or moon: the hour is in the
 * colour, in the light on the horizon at either end of the day, and in the
 * stars, which go as the dawn comes.
 */
import type { ReactNode } from 'react';
import { useNow } from '../hooks/useNow';
import { clock, longDate } from '../utils/day';
import { css, DARK_INK, greeting, horizonLight, hourOf, inkOn, skyAt, starlight, sunTimes, type Rgb } from '../utils/sky';
import JavisMark from './javis/JavisMark';

const STARS = Array.from({ length: 70 }, (_, i) => {
  const r = (n: number) => { const v = Math.sin((i + 1) * n) * 43758.5453; return v - Math.floor(v); };
  return [r(12.9898) * 100, r(78.233) * 62, r(37.719) > 0.8 ? 2 : 1.2, 0.25 + r(93.9) * 0.6] as const;
});

export default function AuthShell({ title, subtitle, children }: {
  title: string;
  subtitle: string;
  children: ReactNode;
}) {
  const now = useNow(15_000);
  const date = new Date(now);
  const hour = hourOf(date);
  const sun = sunTimes(date);
  const sky = skyAt(hour, sun);
  const stars = starlight(sky);
  const light = horizonLight(hour, sun);
  // The sky where the clock stands, near the horizon.
  const behind = sky.low.map((v, i) => sky.top[i] + (v - sky.top[i]) * 0.85) as Rgb;
  const dark = inkOn(behind) === 'dark';
  return (
    <div className="relative min-h-dvh overflow-hidden flex items-center justify-center lg:justify-end"
         style={{ background: `linear-gradient(to bottom, ${css(sky.top)}, ${css(sky.low)})` }}>
      {stars > 0 && (
        <div aria-hidden="true" className="absolute inset-0" style={{ opacity: stars }}>
          {STARS.map(([x, y, s, o], i) => (
            <span key={i} className="absolute rounded-full bg-white" style={{ left: `${x}%`, top: `${y}%`, width: s, height: s, opacity: o }} />
          ))}
        </div>
      )}
      {light.strength > 0.02 && (
        <div aria-hidden="true" className="absolute inset-0"
             style={{
               opacity: light.strength,
               background: `radial-gradient(ellipse 70% 46% at ${light.x * 100}% 104%, rgb(255 226 176 / .85), rgb(255 200 140 / .38) 42%, rgb(255 190 140 / 0) 100%)`,
             }} />
      )}
      <div className={`hidden lg:block absolute left-14 bottom-12 ${dark ? '' : 'text-white'}`} style={dark ? { color: css(DARK_INK) } : undefined}>
        <div className="text-[88px] leading-none font-medium tracking-tighter num">{clock(now)}</div>
        <div className="mt-4 text-lg">{longDate(now)}，{greeting(hour)}</div>
      </div>
      <main className="relative w-full max-w-[400px] m-4 lg:mr-[8vw] rounded-2xl bg-raised text-ink p-7 sm:p-9 shadow-2xl">
        <JavisMark size={34} />
        <h1 className="mt-5 text-[22px] font-semibold tracking-tight">{title}</h1>
        <p className="mt-1 mb-6 text-sm text-ink2">{subtitle}</p>
        {children}
      </main>
    </div>
  );
}
