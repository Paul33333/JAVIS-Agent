/** The conversation's files, with a count; a dot when some landed while the
    panel was closed. */
import { useEffect, useRef, useState } from 'react';
import { useChatStore } from '../../store/chatStore';
import { useJavisStore } from '../../store/javisStore';
import { FolderOpenIcon } from '../icons';

export default function WorkspaceButton() {
  const workspace = useChatStore(s => s.workspace);
  const workspaceOpen = useChatStore(s => s.workspaceOpen);
  const previewFile = useChatStore(s => s.previewFile);
  const toolDetail = useChatStore(s => s.toolDetail);
  const isStreaming = useChatStore(s => s.isStreaming);
  const toggleWorkspace = useChatStore(s => s.toggleWorkspace);

  // A capped listing (files_truncated) counts every file, not the 5000 listed:
  // otherwise the pill sticks at the cap and the new-files dot never fires.
  // The Javis main line's `tasks/` holds reading copies, left out of its
  // panel (the originals are listed there as 任务成果): not counted either.
  const convId = useChatStore(s => s.currentConversationId);
  const isMainline = useJavisStore(s => !!s.mainlineId && s.mainlineId === convId);
  const listed = workspace
    ? (isMainline ? Object.keys(workspace.files).filter(p => !p.startsWith('tasks/')).length
                  : Object.keys(workspace.files).length)
    : 0;
  const count = listed && workspace?.files_truncated && workspace.files_total != null
    ? workspace.files_total : listed;
  // Open but covered by a preview / tool panel is not "showing".
  const visible = workspaceOpen && !previewFile && !toolDetail;

  // Unseen-files dot: the agent writes files mid-run, and without a cue the
  // panel looks static to anyone who isn't already watching it.
  const [hasNew, setHasNew] = useState(false);
  const seenCount = useRef(count);
  useEffect(() => {
    if (visible) {
      seenCount.current = count;
      setHasNew(false);
    } else if (count > seenCount.current) {
      // Only what lands during a run is news; a conversation's files being
      // listed as it opens is not.
      if (isStreaming) setHasNew(true);
      else seenCount.current = count;
    } else {
      seenCount.current = count;
    }
  }, [count, visible, isStreaming]);
  useEffect(() => { setHasNew(false); }, [convId]);

  // The main line keeps the entry even with no files of its own: its panel
  // lists the tasks' results.
  if (count === 0 && !isMainline) return null;

  return (
    <button onClick={toggleWorkspace} title={`工作区文件${count ? `（${count}）` : ''}`} aria-label="工作区文件" aria-pressed={visible}
            className={`icon-btn hit w-auto px-2 gap-1.5 text-[13px] ${visible ? 'text-ink bg-wash' : ''}`}>
      <FolderOpenIcon className="w-[17px] h-[17px]" />
      {count > 0 && <span className="num">{count}</span>}
      {hasNew && <span className="absolute top-1 right-1 w-1.5 h-1.5 rounded-full bg-accent" />}
    </button>
  );
}
