import { createContext, useContext } from 'react';
import { useChatStore } from '../store/chatStore';

/** True inside the public share page: no account, no app shell, no store state.
    What a component does with a file or a sandbox path differs there, and only
    there. */
export const PublicViewContext = createContext(false);

/** Opening a result file: the preview panel in the app. The public page has no
    panel, and the preview's endpoints need a login, so it opens the file's own
    public URL instead. */
export function useOpenFile(): (path: string, url: string) => void {
  const isPublic = useContext(PublicViewContext);
  return (path, url) => {
    if (isPublic) {
      window.open(url, '_blank', 'noopener,noreferrer');
    } else {
      useChatStore.getState().openPreview(path, url);
    }
  };
}
