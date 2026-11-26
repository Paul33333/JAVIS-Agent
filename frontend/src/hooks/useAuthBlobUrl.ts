import { useEffect, useState } from 'react';
import { apiHeaders } from '../store/chatStore';

/**
 * A src usable by <img> for `url`. Internal endpoints (`/api/…`: workspace
 * files, upload thumbnails) need auth headers a bare <img src> can't send, so
 * they are fetched once as a blob; any other URL is returned as-is.
 * `src` is null while an internal URL loads, `failed` once it could not.
 */
export function useAuthBlobUrl(url: string | null | undefined): { src: string | null; failed: boolean } {
  const internal = !!url && url.startsWith('/api/');
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    setBlobUrl(null);
    setFailed(false);
    if (!internal || !url) return;
    let objectUrl: string | null = null;
    let cancelled = false;
    fetch(url, { headers: apiHeaders() })
      .then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); return r.blob(); })
      .then(b => {
        if (cancelled) return;
        objectUrl = URL.createObjectURL(b);
        setBlobUrl(objectUrl);
      })
      .catch(() => { if (!cancelled) setFailed(true); });
    return () => { cancelled = true; if (objectUrl) URL.revokeObjectURL(objectUrl); };
  }, [url, internal]);
  return { src: internal ? blobUrl : (url || null), failed };
}
