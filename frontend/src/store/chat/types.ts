import type { AuthSlice } from './authSlice';
import type { ConversationsSlice } from './conversationsSlice';
import type { HumanSlice } from './humanSlice';
import type { MessagesSlice } from './messagesSlice';
import type { SteerSlice } from './steerSlice';
import type { StreamSlice } from './streamSlice';
import type { TraceSlice } from './traceSlice';
import type { UiSlice } from './uiSlice';

/** The whole chat store: one zustand store assembled from these slices. */
export type ChatState = AuthSlice & ConversationsSlice & MessagesSlice & StreamSlice & UiSlice & HumanSlice & SteerSlice & TraceSlice;
