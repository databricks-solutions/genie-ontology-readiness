import { afterEach } from 'vitest';

// Unmount React trees between tests so queries never see a previous test's DOM.
// Guarded + lazily imported so this setup is harmless in a Node-environment test
// (e.g. the pure scope-invariant suite), where @testing-library/react has no DOM.
afterEach(async () => {
  if (typeof document !== 'undefined') {
    const { cleanup } = await import('@testing-library/react');
    cleanup();
  }
});
