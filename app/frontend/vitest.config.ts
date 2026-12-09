import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

// Dedicated test config (#193) so `npm test` runs DOM component tests without touching
// the production `vite.config.ts` build. jsdom gives the pickers a DOM; globals keeps
// describe/it/expect ambient (and lets @testing-library/react auto-register cleanup).
// A pure-logic test can opt back into Node with a `// @vitest-environment node` header.
export default defineConfig({
  plugins: [react()],
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.{test,spec}.{ts,tsx}'],
  },
});
