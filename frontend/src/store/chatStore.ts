/**
 * The chat store — one zustand store assembled from slices (store/chat/):
 *
 *   auth           login / register / session
 *   conversations  the list, the open conversation, the new-chat draft
 *   messages       the live transcript: SSE events folded into segments
 *   stream         a turn's lifecycle: send, re-attach, recovery, stop, retry
 *   ui             composer, user name, the right-side panel slot
 *   human          desktop takeover + the agent's questions to the user
 *   steer          messages to the running agent + its background sub-agents
 *   trace          sub-agents' live / stored step-by-step trajectories
 *
 * Slices read and write each other's state through the shared `get`/`set`
 * (it is one store), so components keep using `useChatStore` unchanged.
 */
import { create } from 'zustand';
import { createAuthSlice } from './chat/authSlice';
import { syncComposerDraft } from './chat/composerDrafts';
import { createConversationsSlice } from './chat/conversationsSlice';
import { createHumanSlice } from './chat/humanSlice';
import { createMessagesSlice } from './chat/messagesSlice';
import { bindStore } from './chat/shared';
import { createSteerSlice } from './chat/steerSlice';
import { createStreamSlice } from './chat/streamSlice';
import { createTraceSlice } from './chat/traceSlice';
import type { ChatState } from './chat/types';
import { createUiSlice } from './chat/uiSlice';

export const useChatStore = create<ChatState>()((...a) => ({
  ...createAuthSlice(...a),
  ...createConversationsSlice(...a),
  ...createMessagesSlice(...a),
  ...createStreamSlice(...a),
  ...createUiSlice(...a),
  ...createHumanSlice(...a),
  ...createSteerSlice(...a),
  ...createTraceSlice(...a),
}));

bindStore(useChatStore);
useChatStore.subscribe(syncComposerDraft);

export { apiHeaders } from './chat/shared';
export { buildHistory, parseContentIntoInitialSegments } from './chat/messageUtils';
export { composerKey } from './chat/composerDrafts';
export { openNewChat, pendingConversationLoad } from './chat/conversationsSlice';
export type { ChatState } from './chat/types';
