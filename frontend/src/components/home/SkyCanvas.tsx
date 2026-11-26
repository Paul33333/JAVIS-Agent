import { useEffect, useRef } from 'react';
import { skyAt, sunTimes } from '../../utils/sky';

const COLS = 288;   // one per five minutes
const ROWS = 24;

/** A whole day's sky, midnight to midnight, left to right. Drawn small and
    scaled up by the browser: the gradients are smooth, so it costs nothing. */
export default function SkyCanvas({ date, className = '' }: { date: Date; className?: string }) {
  const ref = useRef<HTMLCanvasElement>(null);
  const key = `${date.getFullYear()}-${date.getMonth()}-${date.getDate()}`;
  useEffect(() => {
    const cv = ref.current;
    const ctx = cv?.getContext('2d');
    if (!cv || !ctx) return;
    const sun = sunTimes(date);
    const img = ctx.createImageData(COLS, ROWS);
    for (let x = 0; x < COLS; x++) {
      const { top, low } = skyAt(((x + 0.5) / COLS) * 24, sun);
      for (let y = 0; y < ROWS; y++) {
        const t = (y / (ROWS - 1)) ** 1.25;
        const i = (y * COLS + x) * 4;
        for (let c = 0; c < 3; c++) img.data[i + c] = top[c] + (low[c] - top[c]) * t;
        img.data[i + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);
  }, [key]); // eslint-disable-line react-hooks/exhaustive-deps
  return <canvas ref={ref} width={COLS} height={ROWS} className={`block w-full h-full ${className}`} aria-hidden="true" />;
}
