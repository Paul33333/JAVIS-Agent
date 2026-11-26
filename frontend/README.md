# Frontend

React 18 + TypeScript (strict) + Vite + Tailwind CSS + Zustand. Run it with the backend from the repository root (`bash start.sh`), or alone:

```bash
npm ci
npm run dev        # http://localhost:7333, proxies /api to the backend on :6333
npm test           # vitest (Node 22.12+)
npm run build      # tsc -b && vite build → dist/
```

Ports and the listening address come from the environment (`JAVIS_FRONTEND_PORT`, `BIND_PORT`, `JAVIS_FRONTEND_HOST`, `JAVIS_ALLOWED_HOSTS`; `start.sh` reads them from `.env`). In production nginx serves `dist/` and takes over the `/api` proxy, with the prefix stripped: [`nginx.conf.example`](../nginx.conf.example).

| Where | What |
|---|---|
| `src/App.tsx` | Routes, the app shell, the right-hand panel slot |
| `src/pages/ChatPage.tsx` | Every conversation; the main line adds the day band and the desk (`components/home/`) |
| `src/components/shell/` | Rail, ⌘K palette, phone tabs, page headers |
| `src/components/` | The rest of the UI, one component per file |
| `src/store/` | Zustand stores; `chatStore` is assembled from the slices in `store/chat/` |
| `src/store/liveEvents.ts` | One live event stream per browser, shared by its tabs |
| `src/utils/` | Pure functions, where most of the tests are |
| `public/sw.js` | The service worker: Web Push only, no caching |

Rules that are easy to break:

- **No secret here.** Whatever Vite inlines is public; requests carry the signed-in user's JWT and nothing else (`apiHeaders`).
- **Colours are roles, written once** (`bg-wash`, `text-ink2`): no palette colours, no `dark:` twins. `src/design.test.ts` fails on either.
- **A streamed token re-renders O(1) components.** Nothing above `ChatView` subscribes to `messages`; tool rows stay memoized.
- **No raw HTML in Markdown**, and agent-made HTML runs only in a sandboxed frame without our origin.
- Navigate with react-router; an element with `position: fixed` inside a message is portaled to `<body>`.

Details: [frontend.md](../docs/architecture/frontend.md), [design.md](../docs/architecture/design.md), [runs-and-streaming.md](../docs/architecture/runs-and-streaming.md), [security.md](../docs/architecture/security.md).
