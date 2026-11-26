import { describe, expect, it } from 'vitest';
import { isLoopbackHost } from './thisMachine';

describe('isLoopbackHost', () => {
  it('accepts the loopback names the backend accepts', () => {
    for (const h of ['localhost', '127.0.0.1', '[::1]', '::1', 'LOCALHOST']) expect(isLoopbackHost(h)).toBe(true);
  });
  it('refuses a LAN address or a domain', () => {
    for (const h of ['192.168.1.20', 'mac.local', 'example.com', '']) expect(isLoopbackHost(h)).toBe(false);
  });
});
