import { useAuthBlobUrl } from '../../hooks/useAuthBlobUrl';
import { ImageIcon } from '../icons';

/**
 * One image a dra-look showed the model (`/api/look-image/…`, owner-only, so
 * fetched as an auth-headered blob). `thumb`: the small tile under an
 * activity-feed row; otherwise the full-width view in the ToolDetailPanel,
 * where a click opens it at full size in a new tab.
 */
export default function LookImage({ url, thumb = false }: { url: string; thumb?: boolean }) {
  const { src, failed } = useAuthBlobUrl(url);
  const box = thumb
    ? 'h-14 w-20 rounded-md'
    : 'w-full min-h-[120px] rounded-lg';
  if (!src) {
    return (
      <div
        className={`${box} flex items-center justify-center border border-line bg-wash text-ink4 ${failed ? '' : 'animate-pulse'}`}
        title={failed ? '图片已不可用' : undefined}
      >
        <ImageIcon className="w-4 h-4" />
      </div>
    );
  }
  if (thumb) {
    return (
      <img src={src} alt="Javis 查看的图片"
           className={`${box} object-cover border border-line`} />
    );
  }
  return (
    <a href={src} target="_blank" rel="noopener noreferrer" title="在新标签页查看原图">
      <img src={src} alt="Javis 查看的图片"
           className="block w-full rounded-lg border border-line bg-wash" />
    </a>
  );
}
