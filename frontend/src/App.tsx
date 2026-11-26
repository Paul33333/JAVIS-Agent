import { lazy, Suspense, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Routes, Route, Outlet, Navigate, useMatch } from 'react-router-dom';
import FilePreview from './components/panels/FilePreview';
import AddToProjectButton, { outputPathFor } from './components/projects/AddToProject';
import { buildFileResolver, resultFiles } from './utils/fileRefs';
import ToolDetailPanel from './components/panels/ToolDetailPanel';
import WorkspacePanel from './components/panels/WorkspacePanel';
import DesktopPanel from './components/panels/DesktopPanel';
import Sidebar from './components/sidebar/Sidebar';
import MobileTabs from './components/shell/MobileTabs';
import CommandPalette from './components/shell/CommandPalette';
import JavisMark from './components/javis/JavisMark';
import ChatPage from './pages/ChatPage';
import LoginPage from './pages/LoginPage';
import RegisterPage from './pages/RegisterPage';
import TaskEditor from './components/tasks/TaskEditor';
import TaskNotifier from './components/tasks/TaskNotifier';
import JavisNotifier from './components/javis/JavisNotifier';
import JavisMini from './components/javis/JavisMini';
import { forgetMainline, useJavisStore } from './store/javisStore';
import { useDeskStore } from './store/deskStore';
import { useTaskStore } from './store/taskStore';
import { useProjectStore } from './store/projectStore';
import { useSkillStore } from './store/skillStore';
import { useMcpStore } from './store/mcpStore';
import { useMemoryStore } from './store/memoryStore';
import { useShareStore } from './store/shareStore';
import { useLiveSync } from './hooks/useLiveSync';
import ShareDialog from './components/share/ShareDialog';
import ShareManager from './components/share/ShareManager';
import { useChatStore } from './store/chatStore';
import { useThemeStore } from './store/themeStore';
import { ResponsiveProvider } from './contexts/ResponsiveContext';

// The chat (home) and the sign-in pages are in the first bundle; every other
// page loads when it is first opened.
const TasksPage = lazy(() => import('./pages/TasksPage'));
const JavisConsolePage = lazy(() => import('./pages/JavisConsolePage'));
const TaskDetailPage = lazy(() => import('./pages/TaskDetailPage'));
const ProjectPage = lazy(() => import('./pages/ProjectPage'));
const MemoryPage = lazy(() => import('./pages/MemoryPage'));
const SharePage = lazy(() => import('./pages/SharePage'));
const AccountPage = lazy(() => import('./pages/AccountPage'));
const SkillsPage = lazy(() => import('./pages/SkillsPage'));
const McpPage = lazy(() => import('./pages/McpPage'));
const SkillDetailPage = lazy(() => import('./pages/SkillDetailPage'));
const SharedSkillPage = lazy(() => import('./pages/SkillImportReview'));

/** Another account may sign in to this tab: nothing of the last one stays in
    memory (the chat store clears itself in `logout`). */
function useForgetOnLogout() {
  useEffect(() => useChatStore.subscribe((s, prev) => {
    if (s.token || !prev.token) return;
    for (const store of [useJavisStore, useDeskStore, useTaskStore, useProjectStore, useSkillStore, useMcpStore, useMemoryStore, useShareStore]) {
      const st = store as unknown as { setState: (v: unknown, replace: true) => void; getInitialState: () => unknown };
      st.setState(st.getInitialState(), true);
    }
    forgetMainline();
  }), []);
}

function Splash() {
  return (
    <div className="flex-1 h-dvh flex items-center justify-center bg-page text-ink">
      <JavisMark size={36} state="working" title="加载中" />
    </div>
  );
}

// ── Auth Initializer ──────────────────────────────────────────────────────

function AuthInitializer() {
  const token = useChatStore(s => s.token);
  const currentUser = useChatStore(s => s.currentUser);
  const fetchMe = useChatStore(s => s.fetchMe);
  const authLoading = useChatStore(s => s.authLoading);

  useEffect(() => {
    if (token && !currentUser) {
      fetchMe();
    }
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  if (token && !currentUser && authLoading) {
    return <Splash />;
  }

  return <Outlet />;
}

// ── Protected Route (layout) ──────────────────────────────────────────────

function ProtectedRoute() {
  const token = useChatStore(s => s.token);
  const authLoading = useChatStore(s => s.authLoading);

  if (token && authLoading) {
    return <Splash />;
  }

  if (!token) {
    return <Navigate to="/login" replace />;
  }

  return <Outlet />;
}

// ── App Shell Layout (sidebar + preview + outlet) ─────────────────────────

/** The chat's file preview, with the conversation's files to resolve what a
    Markdown file references. Its own component: these subscriptions change
    with every saved file, and must not re-render the whole shell. */
function ChatFilePreview(props: { file: { name: string; url: string }; onClose: () => void; actions?: ReactNode }) {
  const allFiles = useChatStore(s => s.files);
  const manifestFiles = useChatStore(s => s.workspace?.files);
  const conversationId = useChatStore(s => s.currentConversationId);
  const resolveFile = useMemo(
    () => buildFileResolver(undefined, resultFiles(allFiles), manifestFiles, conversationId),
    [allFiles, manifestFiles, conversationId],
  );
  return <FilePreview {...props} resolveFile={resolveFile} />;
}

function AppShell() {
  const previewFile = useChatStore(s => s.previewFile);
  const closePreview = useChatStore(s => s.closePreview);
  const toolDetail = useChatStore(s => s.toolDetail);
  const workspaceOpen = useChatStore(s => s.workspaceOpen);
  const desktopOpen = useChatStore(s => s.desktopOpen);
  const desktopStreamUrl = useChatStore(s => s.desktopStreamUrl);

  // Right-side slot priority: FilePreview > DesktopPanel > ToolDetailPanel >
  // WorkspacePanel. Closing a preview returns to whatever is beneath it
  // (selections kept in the store); the workspace panel is hidden, not
  // unmounted, so its expansion state survives panels opening on top of it.
  // The desktop window only exists while its turn's stream is live — the
  // store drops the URL at turn end, so no stale window can linger.
  // The right-side panels belong to the chat page; on the task pages they
  // would float beside an unrelated screen (their state is kept for the
  // way back).
  const onChat = !!useMatch('/chat/:id');
  // A task's result files open right beside the 后台 list, too.
  const onConsole = !!useMatch('/javis');
  // A preview of one of this conversation's result files can go to a project.
  const currentConversationId = useChatStore(s => s.currentConversationId);
  // A string selector, not `messages`: the shell (and with it the sidebar)
  // must not re-render on every streamed token.
  const previewPath = useChatStore(
    () => (previewFile ? outputPathFor(currentConversationId, previewFile.url) : null));
  const desktopVisible = onChat && desktopOpen && !!desktopStreamUrl;

  // Changes made in other tabs / devices / by the scheduler, pushed live.
  useLiveSync();

  // What the composer's model / thinking badges offer (the backend profile).
  const loadModelInfo = useChatStore(s => s.loadModelInfo);
  useEffect(() => { loadModelInfo(); }, [loadModelInfo]);

  // The agent is blocked on the user (dra-ask question or desktop hand-off):
  // flag it in the tab title so a user who switched tabs sees it.
  const pendingKind = useChatStore(s => (s.humanRequest?.toJavis ? undefined : s.humanRequest?.kind));
  useEffect(() => {
    if (!pendingKind) return;
    const prev = document.title;
    document.title = (pendingKind === 'desktop' ? '【等你操作】' : '【等你回答】') + prev;
    return () => { document.title = prev; };
  }, [pendingKind]);

  return (
    <ResponsiveProvider>
      <div className="relative flex-1 min-w-0 flex flex-col">
        <div className="flex-1 min-h-0 flex">
          <Sidebar />
          {/* Its own boundary: the rail and the panels stay while a page loads. */}
          <Suspense fallback={<div className="flex-1 min-w-0" />}>
            <Outlet />
          </Suspense>
          {(onChat || onConsole) && previewFile && (
            <ChatFilePreview file={previewFile} onClose={closePreview}
                             actions={onChat && previewPath && currentConversationId && (
                               <AddToProjectButton variant="pill"
                                                   output={{ conversation_id: currentConversationId, path: previewPath, url: previewFile.url }} />
                             )} />
          )}
          {onChat && !previewFile && desktopVisible && <DesktopPanel url={desktopStreamUrl} />}
          {onChat && !previewFile && !desktopVisible && toolDetail && <ToolDetailPanel />}
          {workspaceOpen && <WorkspacePanel hidden={!onChat || !!previewFile || desktopVisible || !!toolDetail} />}
        </div>
        <MobileTabs />
      </div>
      <CommandPalette />
      <TaskEditor />
      <TaskNotifier />
      <JavisNotifier />
      <JavisMini />
      <ShareDialog />
      <ShareManager />
    </ResponsiveProvider>
  );
}

// ── Auth Pages Layout ─────────────────────────────────────────────────────

function AuthLayout() {
  return (
    // Scrolls: the form is taller than a phone held sideways.
    <div className="flex-1 min-w-0 h-dvh overflow-y-auto">
      <Outlet />
    </div>
  );
}

/** `/`: home. For the owner that is the Javis main line; any other account
    gets the new-chat draft, as before. Independent chats are drafted at
    `/new` (openNewChat). */
function HomeRoute() {
  const mainlineId = useJavisStore(s => s.mainlineId);
  const [checked, setChecked] = useState(!!mainlineId);
  useEffect(() => {
    if (mainlineId) return;
    let alive = true;
    useJavisStore.getState().init().finally(() => { if (alive) setChecked(true); });
    return () => { alive = false; };
  }, [mainlineId]);
  if (mainlineId) return <Navigate to={`/chat/${mainlineId}`} replace />;
  return checked ? <ChatPage /> : null;
}

// ── App Root ──────────────────────────────────────────────────────────────

export default function App() {
  const initTheme = useThemeStore(s => s.init);
  useForgetOnLogout();

  // Keeps the `dark` class in sync with the OS when mode === 'system'.
  useEffect(() => initTheme(), [initTheme]);

  return (
    // h-dvh, not h-screen: on iOS Safari 100vh is taller than the visible
    // viewport, so with overflow-hidden the composer ended up behind the
    // browser chrome with no way to scroll to it.
    <div className="h-dvh overflow-hidden bg-page text-ink flex">
      {/* The share page is the only lazy page outside the shell's own boundary. */}
      <Suspense fallback={<Splash />}>
        <Routes>
          {/* Public and read-only: outside AuthInitializer, so opening someone's
              link doesn't touch the viewer's own session. */}
          <Route path="/share/:token" element={<SharePage />} />
          <Route element={<AuthInitializer />}>
            {/* Public routes */}
            <Route element={<AuthLayout />}>
              <Route path="/login" element={<LoginPage />} />
              <Route path="/register" element={<RegisterPage />} />
            </Route>

            {/* Protected routes */}
            <Route element={<ProtectedRoute />}>
              <Route element={<AppShell />}>
                <Route path="/" element={<HomeRoute />} />
                <Route path="/new" element={<ChatPage />} />
                <Route path="/chat/:id" element={<ChatPage />} />
                <Route path="/tasks" element={<TasksPage />} />
                <Route path="/javis" element={<JavisConsolePage />} />
                <Route path="/tasks/:taskId" element={<TaskDetailPage />} />
                <Route path="/projects/:projectId" element={<ProjectPage />} />
                <Route path="/memory" element={<MemoryPage />} />
                <Route path="/account" element={<AccountPage />} />
                <Route path="/skills" element={<SkillsPage />} />
                <Route path="/connectors" element={<McpPage />} />
                <Route path="/skills/builtin/:name" element={<SkillDetailPage />} />
                <Route path="/skills/shared/:token" element={<SharedSkillPage />} />
                <Route path="/skills/:skillId" element={<SkillDetailPage />} />
                <Route path="*" element={<Navigate to="/" replace />} />
              </Route>
            </Route>
          </Route>
        </Routes>
      </Suspense>
    </div>
  );
}
