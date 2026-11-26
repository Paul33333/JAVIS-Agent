/** Hand a fetched blob to the browser as a download. The object URL is
    revoked later, not right after `click()`: Safari and Firefox start the
    download asynchronously and cancel it when the URL is already gone. */
export function saveBlob(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}
