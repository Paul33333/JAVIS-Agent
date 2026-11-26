/** @type {import('tailwindcss').Config} */

/** Every colour is a role, not a hue (docs/architecture/design.md). The values
    live in index.css (`:root` / `:root.dark`), so a class is written once and
    no component carries `dark:` twins. */
const role = name => `rgb(var(--c-${name}) / <alpha-value>)`;

export default {
  darkMode: 'class',
  content: ['./index.html', './src/**/*.{js,ts,jsx,tsx}'],
  theme: {
    extend: {
      colors: {
        page: role('page'),        // the reading surface
        panel: role('panel'),      // rail, side lists
        raised: role('raised'),    // composer, popovers, dialogs
        wash: role('wash'),        // quiet fill: the owner's words, hover, code
        wash2: role('wash2'),      // pressed, selected
        line: role('line'),        // hairline
        line2: role('line2'),      // control outline
        ink: role('ink'),
        ink2: role('ink2'),
        ink3: role('ink3'),
        ink4: role('ink4'),        // placeholder, disabled
        solid: role('solid'),      // the primary button: ink itself
        solid2: role('solid2'),
        onsolid: role('onsolid'),
        // States. Colour always says something: accent = running / a link,
        // ok = finished, warn = needs the owner, bad = failed.
        accent: role('accent'), 'accent-wash': role('accent-wash'),
        ok: role('ok'), 'ok-wash': role('ok-wash'),
        warn: role('warn'), 'warn-wash': role('warn-wash'),
        bad: role('bad'), 'bad-wash': role('bad-wash'),
      },
      // Four steps (design.md, rule 12). `rounded` = `rounded-md`; no 3xl.
      borderRadius: { DEFAULT: '5px', md: '5px', lg: '7px', xl: '9px', '2xl': '12px' },
      boxShadow: {
        sm: 'none',
        md: '0 4px 16px -4px rgb(0 0 0 / 0.12)',
        lg: '0 8px 28px -8px rgb(0 0 0 / 0.18)',
        xl: '0 12px 40px -8px rgb(0 0 0 / 0.24)',
        '2xl': '0 24px 64px -12px rgb(0 0 0 / 0.35)',
      },
      fontFamily: {
        sans: ['"Instrument Sans"', '"PingFang SC"', '"HarmonyOS Sans SC"', '"Microsoft YaHei"', '"Noto Sans SC"', 'system-ui', 'sans-serif'],
        mono: ['"JetBrains Mono"', 'ui-monospace', 'SFMono-Regular', 'Menlo', '"PingFang SC"', '"Microsoft YaHei"', 'monospace'],
      },
      animation: {
        'spin-slow': 'spin 1.5s linear infinite',
        'slide-up': 'slide-up 0.24s cubic-bezier(.2,.8,.2,1)',
        'slide-in-left': 'slide-in-left 0.24s cubic-bezier(.2,.8,.2,1)',
        'fade-in': 'fade-in 0.15s ease-out',
      },
      keyframes: {
        'slide-up': { '0%': { transform: 'translateY(100%)' }, '100%': { transform: 'translateY(0)' } },
        'slide-in-left': { '0%': { transform: 'translateX(-100%)' }, '100%': { transform: 'translateX(0)' } },
        'fade-in': { '0%': { opacity: '0' }, '100%': { opacity: '1' } },
      },
    },
  },
  plugins: [
    // `touch:` — a touch screen (coarse pointer). With `.hit` (index.css):
    // neighbours whose 44px hit areas would overlap are spaced apart there.
    ({ addVariant }) => addVariant('touch', '@media (pointer: coarse)'),
  ],
};
