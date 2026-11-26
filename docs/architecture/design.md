# Design: the day

> Written 2026-11-24, when the owner had the whole web UI redesigned ("颠覆性地重构"). This note is the reason behind the look; it supersedes the visual parts of javis.md §P3.15–18 (the HUD core, the cyan accent, the cool-graphite remap, dark by default, the tasks under Javis in the sidebar) and the styling notes in frontend.md where they disagree. The behaviour those sections describe still holds unless said here.

## The idea

Javis is on all day. So the interface is **a day**: ink on paper, and one large colour — the sky of that day. Everything else is quiet enough that a colour always means something.

What was wrong before, so it does not come back by habit: navy + glowing cyan (what every AI product looks like); a border and a rounded box round every single thing, boxes in boxes; eight equally loud entries in the sidebar; what Javis has in hand two clicks away; a schedule's raw brief shown as if the owner had said it; `**` and backticks in list summaries; a mono face that was never loaded (code rendered in Courier); Google Fonts in the critical path.

## Rules

1. **Colour is information.** Classes name roles (`tailwind.config.js`, values in `index.css`): surfaces `page` / `panel` / `raised` / `wash` / `wash2`, lines `line` / `line2`, text `ink` / `ink2` / `ink3` / `ink4`, primary action `solid` / `onsolid` (ink itself), states `accent` (running, a link) / `ok` (finished) / `warn` (**needs the owner**) / `bad` (failed), each with a `-wash`. Nothing is coloured to be pretty: tool icons, file icons, origin labels and counters are neutral. The one exception is the sky.
2. **A class is written once.** Both themes come from the roles, so no `dark:` twins and no palette colours (`stone-500`, `indigo-100`). `src/design.test.ts` fails on either. No `!` either: the parts are `@layer components`, so a plain utility already wins over `.btn` / `.field` / `.icon-btn` (34 of 39 lines with `!` did nothing, measured). It is needed only against an element selector (`.md-body table`), `.on-sky`, or another utility in the same list; the test holds the list of those. On a part whose hover sets a colour, write the state twice (`text-bad hover:text-bad`).
3. **Hairlines and air, not boxes.** A page is sections separated by a line (`card` = `border-t`); a list is rows with `divide-y`. A box is for something that floats (`.pop`), takes input (`.field`, the composer), or is a distinct object (a file list, a proposal card). Never a box in a box.
4. **Time is a first-class column.** Tasks, notices, follow-ups, the schedule and the desk put the clock first, in tabular figures (`.num`); days head their groups.
5. **Words over badges.** A state is a coloured word beside the name (`已连接`, `新结果`, `等你`), not a pill. Counts (the rail's) are the exception. `新结果` is green and for a task that finished; one that failed or was stopped and is unopened says `未看`, in ink: green beside 失败 contradicts itself. A red word is a failure — a destructive button is ink until it is hovered or armed.
6. **Secondary actions appear on hover or focus** (`md:opacity-0 md:group-hover:opacity-100 focus-within:opacity-100`), always visible on touch. Primary action top right of the page, one per page.
7. **Plain text in lists**: summaries go through `utils/plainText.ts`.
8. **Type**: Instrument Sans (Latin, self-hosted, `src/assets/fonts`) over the system's Chinese face; its unicode-range leaves Chinese punctuation to the Chinese face. JetBrains Mono for code only — names (skills, connectors) are not code. The scale: 10 counters, glyphs and dots · 11 labels under an icon, chart axes, key caps · 12 (`text-xs`) meta, tool output · 13 secondary text, controls · 14 (`text-sm`) · 15 a row's title, lead text · 16 (`text-base`) an answer, a section's title · 18 (`text-lg`) a sub-page's title, the band's greeting on a phone · 22 the greeting, a row's figure · 26 a page's title · 32 the hero · 88 the sign-in clock. No halves; the test holds it. `body` has a little `word-spacing` (Instrument Sans's space is narrow between Chinese and Latin); code resets it and has no ligatures, or text drawn in spaces loses its columns.
9. **Parts** are in `index.css` `@layer components`: `.btn-solid`, `.btn-line`, `.btn-quiet`, `.btn-sm`, `.icon-btn`, `.field`, `.seg`, `.pop`, `.page-col`; `components/shell/PageHeader.tsx` (`PageHeader`, `Page`, `Tabs`); `components/ui/Switch.tsx` (the only switch). Use them before writing a new one.
10. **Motion** says something is happening now: `.live-text` (the running row), `mark-run` (the mark), a pulse on amber. What floats over the page (popovers, dialogs and their scrim, toasts) may fade in; content — messages, lists, search results, the hero, a request — is simply there. Everything stops for `prefers-reduced-motion`, by one rule on `*` in `index.css`; a search hit's highlight keeps its time, because where it landed is information.
11. Theme defaults to the system's (`themeStore` + the pre-paint script in `index.html`, kept in step).
12. **Radius** has four steps: 5 (`rounded`, `rounded-md`) things inside a line — inline code, a mini button; 7 (`lg`) controls; 9 (`xl`) rows, panels, popovers; 12 (`2xl`) what stands alone — dialogs, sheets, the composer, the owner's words, the sign-in card. Circles are `rounded-full`. `rounded-sm` (2) is for a highlighted word and a site's icon.
13. **Words.** The agent is **Javis** in every interface sentence, or no subject at all where the sentence reads without one (`中途不会向你提问`); a sub-agent is **子代理**; the owner is **你**. "Agent" stays only as the name of the Agent Skills format, and "不进主线" (not "不经过 Javis") says what an independent chat is. The interface once said Agent in some 50 places (the research workstation's word), Javis in others, and both 子代理 and 子智能体; `src/design.test.ts` now fails on the old words.

## The sky (`utils/sky.ts`, `components/home/`)

`skyAt(hour)` gives zenith and horizon colours from keyframes tied to sunrise and sunset; `sunTimes` is a seasonal curve, not an almanac. `SkyCanvas` draws a day as 288 × 24 pixels, scaled up by the browser.

**`DayBand`** is the main line's head: the day from midnight to midnight, left to right. Past hours have their colour; hours to come are greyed (`backdrop-grayscale`) and take it on as the day passes. The sun or moon stands at now. Marks (`utils/day.ts` `dayMarks`) are what Javis did and will do today — scheduled runs, tasks, follow-ups, notices — each a link with a tooltip; marks too close together stack. The band's two ends are night in every season (tested), which is why the greeting is white on the left and the controls white on the right; a scrim covers the case where a long sentence outgrows the night. The sentence is `statusLine`, amber when something waits on the owner.

The sign-in page paints the sky of this minute, with the clock. No sun or moon there: a glowing disc read as a CSS demo (and stood in mid-air at sunset, with no horizon to set on). The hour is in the colour, in a light on the horizon around sunrise (left) and sunset (right) — `horizonLight` — and in the stars, which fade as the dawn gets its colour (`starlight`). The clock's ink is whichever of two reads better, tested for every month.

## Navigation

- **`shell/Rail`** (68px): Javis, 后台, 定时任务, 对话 | 记忆, 技能, 连接器 (the names the agent's prompts use), then search and the account menu. `usePlaces` decides what each says (counts amber for what waits on the owner, green for results, a blue light for work under way) and is shared with the phone's tab bar and the palette. `shell/sections.ts` `useSection` decides where you are; a task's conversation belongs to 后台.
- **The conversation list** (`Sidebar.tsx`) belongs to the 对话 section: beside the rail there, nowhere else. Same behaviour as before (search, projects, groups, archive, selection, drag and drop), resizable, collapsible. `--sidebar-width` = rail + list, published as before.
- **⌘K** (`shell/CommandPalette`): places, actions, recent conversations, and the server's content search over everything, the main line and tasks included. It replaces ⌘K-focuses-the-sidebar-search. A place or an action whose name the query begins comes first. 对话 on the rail returns to the chat last open there; from inside the section, a new one.
- **Phones** (`shell/MobileTabs`): the places as a tab bar; 对话 opens the list as a drawer, 更多 the rest. The bar hides while a textarea has focus, so **the composer must not autofocus on a coarse pointer** (it did, and the bar never showed).

## Home

`pages/ChatPage.tsx`. The main line = `DayBand` + transcript + **`home/Desk`** (≥ xl a column, remembered in `javis-desk`; below, a drawer from the band's button; gives way to any right-side panel). The desk holds, in this order and only when present: 等你, 在办, 新结果, 接下来 (`agenda`: scheduled tasks and follow-ups merged), 盯着, 最近告诉过你. Data: `javisStore`, `taskStore`, `deskStore` (`useDeskLive`).

Other conversations have `ChatHeader`: the title and one line saying what it is (task and its state, schedule, project, archived + 恢复). The banners are gone.

**Layout before `init` answers.** `mainlineId` is unknown on a reload, so `useMainlineForLayout` falls back to last time's id (localStorage `javis-mainline`): without it every reload of home flashed the conversation list. Layout only — behaviour follows `mainlineId`.

**Signing out** resets every account store (`App.useForgetOnLogout`), not only the chat's: another account may sign in to the same tab.

## Transcript

- One left edge, no avatars. The owner's words are a filled block (`USER_BUBBLE_CLASS`, shared with the share page), long ones folded; Javis's answer is plain text under it.
- A day line opens each day. An event turn is a log line (`JavisEventCards`): icon, what, a rule, the clock; its brief / report / data unfolds.
- **`TurnProcess`**: a settled turn's process in one line — steps, duration, and a strip with one stroke per step, as wide as it took (log), red where it failed, blue for a sub-agent. The rows mount only while open.
- Files are rows of one list. Sources, copy / share / 存成技能 and the time share the last line; tokens are in the time's tooltip. Non-last turns show that line on hover.
- A task's result files open beside the 后台 list too (`/javis` hosts the preview). The page puts the chat's own open preview aside while mounted and gives it back.

## The mark (`JavisMark`)

A lowercase j that is also a sun over a horizon: the bowl in the text colour, the dot the status light (blue idle; a light runs along the bowl while working; amber pulsing = needs you; hollow = offline). A green dot in the bowl: a result waits unopened. On the rail the mark carries no green dot (后台's count says it) and its own count stands below the status light (`badgeLow`): on top of it, it hid the light exactly when it was amber. The green dot is for the mini window and the tab icon. `faviconSvg` has the same bowl on a dark tile, with larger dots and a heavier line so they survive 16px; the PNGs in `public/` and the inline favicon in `index.html` are drawn from it — keep the three in step.
