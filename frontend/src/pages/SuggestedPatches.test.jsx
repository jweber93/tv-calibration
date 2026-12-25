import { render, screen, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { SuggestedPatches } from './SuggestedPatches';
import { api } from '../api/client';

const patches = [{ r: 1, g: 1, b: 1, nits: 1, priority: 'high', label: 'p1' }];

describe('SuggestedPatches', () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });

  it('shows how far a partial run got and why it stopped', async () => {
    render(
      <SuggestedPatches
        session={{ id: 's1' }}
        getSuggestedPatches={vi.fn().mockResolvedValue({ optimization: { patches, confidence: 0.8 } })}
        runSuggestedPatches={vi.fn().mockResolvedValue({
          accepted: 20, succeeded: 10, complete: false, error: 'bridge timed out',
          results: Array.from({ length: 10 }, (_, i) => ({ label: `p${i}`, ok: true })),
        })}
      />,
    );
    fireEvent.click(await screen.findByText('Run These Patches'));
    expect(await screen.findByText(/Stopped after 10 of 20 patches: bridge timed out/)).toBeTruthy();
  });

  it('allows a run more time than a normal request, per patch', async () => {
    const timers = vi.spyOn(globalThis, 'setTimeout');
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: () => ({}) }));
    await api.runSuggestedPatches('s1', Array(30).fill(patches[0]));
    expect(timers).toHaveBeenCalledWith(expect.any(Function), 30000 + 30 * 25000);
  });
});
