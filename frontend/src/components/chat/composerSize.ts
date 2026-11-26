import { createContext } from 'react';

/**
 * How much room the composer's toolbar has, for the badges inside it (they
 * come in through `modelBadge` and cannot see the toolbar): `compact` on a
 * phone, `tiny` on the narrowest ones. Measured by ChatInput.
 */
export type ComposerSize = 'full' | 'compact' | 'tiny';
export const ComposerSizeContext = createContext<ComposerSize>('full');
