/** The page is open on the machine running the backend: only then can a
    button on it open a folder in that machine's file manager (from a phone
    on the LAN it would pop a window on a screen nobody is looking at). The
    backend checks the same thing on the request's Origin. */
export function isLoopbackHost(hostname: string): boolean {
  const h = hostname.toLowerCase().replace(/^\[|\]$/g, '');
  return h === 'localhost' || h === '127.0.0.1' || h === '::1';
}
