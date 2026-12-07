// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createElement } from 'react';
import AdminPanel from '../src/components/AdminPanel';
import type { AdminSettings } from '../src/types';

// The Admin panel fetches /api/admin/settings, renders the runtime-adjustable
// settings vs the read-only deploy-time section, submits an override, and shows
// loading / error / degraded / read-only states.

function okRes(payload: unknown) {
  return { ok: true, status: 200, statusText: 'OK', json: async () => payload, text: async () => '' };
}
function errRes(status: number, body = '') {
  return { ok: false, status, statusText: 'ERR', json: async () => ({}), text: async () => body };
}

function basePayload(overrides: Partial<AdminSettings> = {}): AdminSettings {
  return {
    can_edit: true,
    persistence: { lakebase_enabled: true, history_ready: true, persisted: true },
    runtime_settings: [
      {
        key: 'PROBE_GENIE_MCP', label: 'Run the live Genie-MCP probe', description: 'diagnostic only',
        type: 'bool', control: 'toggle', sensitive: false, options: null,
        value: false, default: false, source: 'default',
      },
      {
        key: 'FORCE_SP', label: 'Force SP-only mode', description: 'identity behavior',
        type: 'bool', control: 'toggle', sensitive: true, options: null,
        value: true, default: false, source: 'override',
        updated_by: 'admin@example.com', updated_at: '2026-01-01T00:00:00Z',
      },
      {
        key: 'DEFAULT_MODEL', label: 'Default model', description: 'plan/chat',
        type: 'str', control: 'model', sensitive: false, options: 'models',
        value: 'm1', default: 'm1', source: 'default',
      },
      {
        key: 'ASSESS_CATALOGS', label: 'Default scope', description: 'catalogs',
        type: 'list', control: 'catalogs', sensitive: false, options: null,
        value: [], default: [], source: 'default',
      },
    ],
    deploy_time_settings: [
      { key: 'USE_LAKEBASE', label: 'Lakebase history enabled', value: 'true', rationale: 'infra wiring' },
    ],
    model_options: ['m1', 'm2'],
    ...overrides,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('AdminPanel', () => {
  beforeEach(() => {
    vi.stubGlobal('fetch', vi.fn());
  });

  it('renders runtime settings vs read-only deploy-time settings with source badges', async () => {
    (fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce(okRes(basePayload()));
    render(createElement(AdminPanel));

    expect(await screen.findByTestId('row-PROBE_GENIE_MCP')).toBeTruthy();
    // Runtime-adjustable controls present.
    expect(screen.getByTestId('setting-PROBE_GENIE_MCP')).toBeTruthy();
    expect(screen.getByTestId('setting-DEFAULT_MODEL')).toBeTruthy();
    // Source badges: FORCE_SP is overridden, PROBE is default.
    expect(screen.getByTestId('row-FORCE_SP').querySelector('[data-testid="source-override"]')).toBeTruthy();
    expect(screen.getByTestId('row-PROBE_GENIE_MCP').querySelector('[data-testid="source-default"]')).toBeTruthy();
    // Security-sensitive marker on FORCE_SP.
    expect(screen.getByTestId('sensitive-FORCE_SP')).toBeTruthy();
    // Deploy-time section is read-only.
    expect(screen.getByTestId('deploy-USE_LAKEBASE')).toBeTruthy();
  });

  it('submits a changed override via PUT with the right body', async () => {
    const f = fetch as unknown as ReturnType<typeof vi.fn>;
    f.mockResolvedValueOnce(okRes(basePayload())); // GET
    const saved = basePayload();
    saved.runtime_settings[0] = { ...saved.runtime_settings[0], value: true, source: 'override' };
    saved.applied = ['PROBE_GENIE_MCP'];
    f.mockResolvedValueOnce(okRes(saved)); // PUT

    render(createElement(AdminPanel));
    const toggle = (await screen.findByTestId('setting-PROBE_GENIE_MCP')) as HTMLInputElement;
    fireEvent.click(toggle); // false -> true

    const save = screen.getByTestId('admin-save');
    await waitFor(() => expect(save.hasAttribute('disabled')).toBe(false));
    fireEvent.click(save);

    await waitFor(() => expect(f).toHaveBeenCalledTimes(2));
    const [url, init] = f.mock.calls[1];
    expect(url).toContain('/api/admin/settings');
    expect(init.method).toBe('PUT');
    expect(JSON.parse(init.body)).toEqual({ settings: { PROBE_GENIE_MCP: true } });
    expect(await screen.findByTestId('admin-notice')).toBeTruthy();
  });

  it('shows the degraded banner when persistence is off', async () => {
    (fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce(
      okRes(basePayload({ persistence: { lakebase_enabled: false, history_ready: false, persisted: false } }))
    );
    render(createElement(AdminPanel));
    expect(await screen.findByTestId('admin-degraded')).toBeTruthy();
  });

  it('shows read-only and disables controls when the caller is not an admin', async () => {
    (fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce(okRes(basePayload({ can_edit: false })));
    render(createElement(AdminPanel));
    expect(await screen.findByTestId('admin-readonly')).toBeTruthy();
    expect((screen.getByTestId('setting-PROBE_GENIE_MCP') as HTMLInputElement).disabled).toBe(true);
    expect(screen.queryByTestId('admin-save')).toBeNull();
  });

  it('shows an error state when the fetch fails', async () => {
    (fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce(errRes(500, 'boom'));
    render(createElement(AdminPanel));
    expect(await screen.findByTestId('admin-error')).toBeTruthy();
  });

  it('shows the loading state while the request is pending, then the loaded view', async () => {
    let resolveGet: (v: unknown) => void = () => {};
    const pending = new Promise((r) => {
      resolveGet = r;
    });
    (fetch as unknown as ReturnType<typeof vi.fn>).mockReturnValueOnce(pending);

    render(createElement(AdminPanel));
    // Loading UI is shown while the GET is in flight.
    expect(screen.getByTestId('admin-loading')).toBeTruthy();
    expect(screen.queryByTestId('row-PROBE_GENIE_MCP')).toBeNull();

    resolveGet(okRes(basePayload()));
    // Transitions to the loaded view and the loading UI is gone.
    expect(await screen.findByTestId('row-PROBE_GENIE_MCP')).toBeTruthy();
    expect(screen.queryByTestId('admin-loading')).toBeNull();
  });

  it('surfaces a save error when the PUT fails', async () => {
    const f = fetch as unknown as ReturnType<typeof vi.fn>;
    f.mockResolvedValueOnce(okRes(basePayload())); // GET
    f.mockResolvedValueOnce(errRes(500, 'nope')); // PUT fails

    render(createElement(AdminPanel));
    fireEvent.click(await screen.findByTestId('setting-PROBE_GENIE_MCP'));
    const save = screen.getByTestId('admin-save');
    await waitFor(() => expect(save.hasAttribute('disabled')).toBe(false));
    fireEvent.click(save);
    expect(await screen.findByTestId('admin-save-error')).toBeTruthy();
  });

  it('keeps the raw catalog draft while typing (comma not eaten) and parses on save', async () => {
    const f = fetch as unknown as ReturnType<typeof vi.fn>;
    f.mockResolvedValueOnce(okRes(basePayload())); // GET
    const saved = basePayload();
    saved.applied = ['ASSESS_CATALOGS'];
    f.mockResolvedValueOnce(okRes(saved)); // PUT

    render(createElement(AdminPanel));
    const input = (await screen.findByTestId('setting-ASSESS_CATALOGS')) as HTMLInputElement;
    // A comma mid-entry (with trailing space) is preserved in the field, not eaten.
    fireEvent.change(input, { target: { value: 'sales, ' } });
    expect(input.value).toBe('sales, ');
    fireEvent.change(input, { target: { value: 'sales, marketing' } });

    const save = screen.getByTestId('admin-save');
    await waitFor(() => expect(save.hasAttribute('disabled')).toBe(false));
    fireEvent.click(save);
    await waitFor(() => expect(f).toHaveBeenCalledTimes(2));
    expect(JSON.parse(f.mock.calls[1][1].body)).toEqual({
      settings: { ASSESS_CATALOGS: ['sales', 'marketing'] },
    });
  });

  it('shows the degraded banner to non-admin viewers too', async () => {
    (fetch as unknown as ReturnType<typeof vi.fn>).mockResolvedValueOnce(
      okRes(
        basePayload({
          can_edit: false,
          persistence: { lakebase_enabled: false, history_ready: false, persisted: false },
        })
      )
    );
    render(createElement(AdminPanel));
    expect(await screen.findByTestId('admin-readonly')).toBeTruthy();
    expect(screen.getByTestId('admin-degraded')).toBeTruthy();
  });
});
