import { act, renderHook } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { useSession } from './useSession';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getSession: vi.fn(),
    getProfiles: vi.fn(),
    getPrefs: vi.fn(),
    saveBridgeUrl: vi.fn(),
    getWatchStatus: vi.fn(),
    getBridgeStatus: vi.fn(),
    getAdbStatus: vi.fn(),
    getDogegenStatus: vi.fn(),
    deleteSession: vi.fn(),
    createSession: vi.fn(),
    configureLlm: vi.fn(),
    saveTvSettings: vi.fn(),
    runSuggestedPatches: vi.fn(),
    startWatch: vi.fn(),
    stopWatch: vi.fn(),
    savePrefs: vi.fn(),
    setSignalRange: vi.fn(),
    triggerMeasure: vi.fn(),
  },
}));

class MockEventSource {
  constructor(url) {
    this.url = url;
    this.listeners = {};
    this.closeCallCount = 0;
    MockEventSource.instances.push(this);
  }
  addEventListener(type, cb) {
    (this.listeners[type] ||= []).push(cb);
  }
  close() { this.closeCallCount++; }
  emit(type, data) {
    (this.listeners[type] || []).forEach(cb => cb({ data: JSON.stringify(data) }));
  }
  emitRaw(type, raw) {
    // Bypass the JSON.stringify wrapper to dispatch a literal (possibly invalid) payload.
    (this.listeners[type] || []).forEach(cb => cb({ data: raw }));
  }
  open() { this.onopen?.({}); }
  fail() { this.onerror?.({}); }
}
MockEventSource.instances = [];

const SID = 'test-session-llm';
const LLM_STREAM_URL = `/api/session/${SID}/llm/stream`;

describe('useSession LLM SSE streaming flag', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'log').mockImplementation(() => {});

    // Session with LLM configured so startLlmSSE() runs on load.
    api.getSession.mockResolvedValue({
      id: SID,
      llm_config: { endpoint: 'http://llm.example:8080/v1', model: 'test-model' },
    });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.saveBridgeUrl.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false, path: null, error: null, last_import: null });
    api.getBridgeStatus.mockResolvedValue({});
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  async function waitForLlmStream() {
    await vi.waitFor(() => {
      const es = MockEventSource.instances.find(i => i.url === LLM_STREAM_URL);
      expect(es).toBeTruthy();
    });
    return MockEventSource.instances.find(i => i.url === LLM_STREAM_URL);
  }

  it('clears llmStreaming on an llm_insight event with empty text (issue #677)', async () => {
    const { result, unmount } = renderHook(() => useSession());
    try {
      const es = await waitForLlmStream();

      act(() => {
        es.emit('llm_start', { phase: 'gamma' });
      });
      expect(result.current.llmStreaming).toBe(true);

      // Backend broadcasts text: "" for an empty LLM completion (content-filtered,
      // truncated, or a provider that returns empty content).
      act(() => {
        es.emit('llm_insight', { phase: 'gamma', text: '' });
      });

      expect(result.current.llmStreaming).toBe(false);
      // The empty text is rejected as malformed, so no insight is stored.
      expect(result.current.llmInsight).toBeNull();
    } finally {
      unmount();
    }
  });

  it('still clears llmStreaming for a valid llm_insight payload', async () => {
    const { result, unmount } = renderHook(() => useSession());
    try {
      const es = await waitForLlmStream();

      act(() => {
        es.emit('llm_start', { phase: 'gamma' });
      });
      expect(result.current.llmStreaming).toBe(true);

      act(() => {
        es.emit('llm_insight', { phase: 'gamma', text: 'Gamma looks off around 50% signal.' });
      });

      expect(result.current.llmStreaming).toBe(false);
      expect(result.current.llmInsight).toMatchObject({
        phase: 'gamma',
        text: 'Gamma looks off around 50% signal.',
      });
    } finally {
      unmount();
    }
  });

  it('clears llmStreaming on an llm_error event', async () => {
    const { result, unmount } = renderHook(() => useSession());
    try {
      const es = await waitForLlmStream();

      act(() => {
        es.emit('llm_start', { phase: 'gamma' });
      });
      expect(result.current.llmStreaming).toBe(true);

      act(() => {
        es.emit('llm_error', { error: 'LLM request failed' });
      });

      expect(result.current.llmStreaming).toBe(false);
    } finally {
      unmount();
    }
  });

  it('clears llmStreaming and warns when the llm_insight payload is not valid JSON', async () => {
    const { result, unmount } = renderHook(() => useSession());
    try {
      const es = await waitForLlmStream();

      act(() => {
        es.emit('llm_start', { phase: 'gamma' });
      });
      expect(result.current.llmStreaming).toBe(true);

      // Dispatch a raw, non-JSON payload directly to the listener so the
      // try/catch in useSession runs and the finally block must clear the flag.
      act(() => {
        es.emitRaw('llm_insight', 'not-json{');
      });

      expect(result.current.llmStreaming).toBe(false);
      expect(result.current.llmInsight).toBeNull();
      expect(console.warn).toHaveBeenCalledWith(
        '[LLM] malformed insight payload',
        { eventData: 'not-json{' },
        expect.any(Error)
      );
    } finally {
      unmount();
    }
  });

  it('closes the LLM EventSource on unmount', async () => {
    const { unmount } = renderHook(() => useSession());
    const es = await waitForLlmStream();
    expect(es.closeCallCount).toBe(0);
    unmount();
    expect(es.closeCallCount).toBeGreaterThan(0);
  });
});

describe('useSession bridge URL on load', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    api.getSession.mockResolvedValue(null);
    api.getProfiles.mockResolvedValue([]);
    api.getWatchStatus.mockResolvedValue({ watching: false });
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
  });

  it.each(['http://bridge.lan:7070', ''])('adopts the server URL %j without writing it back', async (url) => {
    api.getPrefs.mockResolvedValue({ bridge_url: url });
    const { result } = renderHook(() => useSession());
    await act(async () => {});
    expect(result.current.bridgeUrl).toBe(url);
    expect(api.saveBridgeUrl).not.toHaveBeenCalled();
  });
});

describe('useSession SSE retry reset (#728)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    vi.useFakeTimers();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});
    api.getSession.mockResolvedValue({
      id: SID,
      llm_config: { endpoint: 'http://llm.example:8080/v1', model: 'test-model' },
    });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false });
    api.getBridgeStatus.mockResolvedValue({});
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
    api.deleteSession.mockResolvedValue({});
    api.createSession.mockResolvedValue({ id: 'new-session-no-llm', llm_config: {} });
    api.configureLlm.mockResolvedValue({});
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  async function renderSession() {
    const rendered = renderHook(() => useSession());
    await act(async () => {});
    return rendered;
  }

  function streams(url) {
    return MockEventSource.instances.filter(es => es.url === url);
  }

  it.each([['session', `/events/${SID}`], ['LLM', LLM_STREAM_URL]])(
    '%s stream still reconnects after 12 open-then-drop cycles',
    async (_label, url) => {
      const { unmount } = await renderSession();
      try {
        expect(streams(url)).toHaveLength(1);
        for (let i = 0; i < 12; i++) {
          const es = streams(url).at(-1);
          act(() => {
            es.open();
            es.fail();
          });
          await act(async () => { await vi.runOnlyPendingTimersAsync(); });
        }
        expect(streams(url)).toHaveLength(13);
      } finally {
        unmount();
      }
    }
  );

  it.each([
    ['session', `/events/${SID}`, 'sessionStreamDown', 'reconnectSSE'],
    ['LLM', LLM_STREAM_URL, 'llmStreamDown', 'reconnectLlmSSE'],
  ])(
    '%s stream gives up after 10 consecutive failures and offers a reconnect action (#728)',
    async (_label, url, downKey, reconnectKey) => {
      const { result, unmount } = await renderSession();
      try {
        for (let i = 0; i < 10; i++) {
          const es = streams(url).at(-1);
          act(() => { es.fail(); });
          if (i < 9) {
            await act(async () => { await vi.runOnlyPendingTimersAsync(); });
          }
        }
        expect(streams(url)).toHaveLength(10);
        expect(result.current[downKey]).toBe(true);
        act(() => { result.current[reconnectKey](); });
        await act(async () => {});
        expect(streams(url)).toHaveLength(11);
        expect(result.current[downKey]).toBe(false);
      } finally {
        unmount();
      }
    }
  );

  async function exhaustRetries(url) {
    for (let i = 0; i < 10; i++) {
      const es = streams(url).at(-1);
      act(() => { es.fail(); });
      if (i < 9) {
        await act(async () => { await vi.runOnlyPendingTimersAsync(); });
      }
    }
  }

  it('clears llmStreamDown on deleteSession', async () => {
    const { result, unmount } = await renderSession();
    try {
      await exhaustRetries(LLM_STREAM_URL);
      expect(result.current.llmStreamDown).toBe(true);
      await act(async () => { await result.current.deleteSession(); });
      expect(result.current.llmStreamDown).toBe(false);
    } finally {
      unmount();
    }
  });

  it('clears llmStreamDown on createSession without LLM config', async () => {
    const { result, unmount } = await renderSession();
    try {
      await exhaustRetries(LLM_STREAM_URL);
      expect(result.current.llmStreamDown).toBe(true);
      await act(async () => { await result.current.createSession('u8g', 100); });
      expect(result.current.llmStreamDown).toBe(false);
    } finally {
      unmount();
    }
  });

  it('clears llmStreamDown when LLM settings are removed', async () => {
    const { result, unmount } = await renderSession();
    try {
      await exhaustRetries(LLM_STREAM_URL);
      expect(result.current.llmStreamDown).toBe(true);
      api.getSession.mockResolvedValueOnce({ id: SID, llm_config: {} });
      await act(async () => { await result.current.configureLlm({ endpoint: '', model: '' }); });
      expect(result.current.llmStreamDown).toBe(false);
    } finally {
      unmount();
    }
  });

  it.each([
    ['no llm_config', undefined],
    ['empty llm_config', {}],
    ['missing model', { endpoint: 'http://llm.example:8080/v1', model: '' }],
    ['missing endpoint', { endpoint: '', model: 'test-model' }],
  ])('reconnectLlmSSE does nothing when session has %s', async (_label, llmConfig) => {
    api.getSession.mockResolvedValue({ id: SID, llm_config: llmConfig });
    const { result, unmount } = await renderSession();
    try {
      expect(streams(LLM_STREAM_URL)).toHaveLength(0);
      act(() => { result.current.reconnectLlmSSE(); });
      await act(async () => {});
      expect(streams(LLM_STREAM_URL)).toHaveLength(0);
    } finally {
      unmount();
    }
  });

  it('clears sessionStreamDown on deleteSession', async () => {
    const { result, unmount } = await renderSession();
    try {
      await exhaustRetries(`/events/${SID}`);
      expect(result.current.sessionStreamDown).toBe(true);
      await act(async () => { await result.current.deleteSession(); });
      expect(result.current.sessionStreamDown).toBe(false);
    } finally {
      unmount();
    }
  });

  it('cancels pending session retry timer and invalidates stale onerror on deleteSession', async () => {
    const sessionUrl = `/events/${SID}`;
    const { result, unmount } = await renderSession();
    try {
      const initialEs = streams(sessionUrl).at(-1);
      // Fail once to arm the retry timer
      act(() => { initialEs.fail(); });
      expect(streams(sessionUrl)).toHaveLength(1);

      // Start Over during the pending retry
      await act(async () => { await result.current.deleteSession(); });

      // Pending retry timer must not fire
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(streams(sessionUrl)).toHaveLength(1);
      expect(result.current.sessionStreamDown).toBe(false);

      // Stale onerror from the old EventSource must be ignored (sseGenRef bumped)
      act(() => { initialEs.fail(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000); });
      expect(streams(sessionUrl)).toHaveLength(1);
      expect(result.current.sessionStreamDown).toBe(false);
    } finally {
      unmount();
    }
  });

  it('closes and nulls the session EventSource on deleteSession', async () => {
    const sessionUrl = `/events/${SID}`;
    const { result, unmount } = await renderSession();
    const initialEs = streams(sessionUrl).at(-1);
    expect(initialEs.closeCallCount).toBe(0);
    await act(async () => { await result.current.deleteSession(); });
    expect(initialEs.closeCallCount).toBe(1);
    unmount();
    expect(initialEs.closeCallCount).toBe(1);
  });

  it('ignores a second deleteSession while the first is in flight (#859)', async () => {
    const sessionUrl = `/events/${SID}`;
    let resolveDelete;
    api.deleteSession.mockReset();
    api.deleteSession
      .mockImplementationOnce(() => new Promise((resolve) => { resolveDelete = resolve; }))
      .mockRejectedValue(new Error('404'));
    const { result, unmount } = await renderSession();
    try {
      await act(async () => {
        const first = result.current.deleteSession();
        const second = result.current.deleteSession();
        await second;
        resolveDelete({});
        await first;
      });
      expect(api.deleteSession).toHaveBeenCalledTimes(1);
      expect(streams(sessionUrl)).toHaveLength(1);
      expect(result.current.session).toBeNull();
    } finally {
      unmount();
    }
  });

  it('restarts session and LLM streams and rethrows when deleteSession fails', async () => {
    const sessionUrl = `/events/${SID}`;
    const err = new Error('delete failed');
    api.deleteSession.mockRejectedValueOnce(err);
    const { result, unmount } = await renderSession();
    try {
      expect(streams(sessionUrl)).toHaveLength(1);
      expect(streams(LLM_STREAM_URL)).toHaveLength(1);
      const initialSessionEs = streams(sessionUrl).at(-1);
      const initialLlmEs = streams(LLM_STREAM_URL).at(-1);

      let caught;
      await act(async () => {
        try {
          await result.current.deleteSession();
        } catch (e) {
          caught = e;
        }
      });

      expect(caught).toBe(err);
      expect(result.current.session?.id).toBe(SID);
      expect(initialSessionEs.closeCallCount).toBe(1);
      expect(initialLlmEs.closeCallCount).toBe(1);
      expect(streams(sessionUrl)).toHaveLength(2);
      expect(streams(LLM_STREAM_URL)).toHaveLength(2);
      expect(streams(sessionUrl).at(-1).closeCallCount).toBe(0);
      expect(streams(LLM_STREAM_URL).at(-1).closeCallCount).toBe(0);
    } finally {
      unmount();
    }
  });

  it('restarts only session stream when deleteSession fails without LLM config', async () => {
    const sessionUrl = `/events/${SID}`;
    const err = new Error('delete failed');
    api.getSession.mockResolvedValue({ id: SID, llm_config: {} });
    api.deleteSession.mockRejectedValueOnce(err);
    const { result, unmount } = await renderSession();
    try {
      expect(streams(sessionUrl)).toHaveLength(1);
      expect(streams(LLM_STREAM_URL)).toHaveLength(0);
      const initialSessionEs = streams(sessionUrl).at(-1);

      let caught;
      await act(async () => {
        try {
          await result.current.deleteSession();
        } catch (e) {
          caught = e;
        }
      });

      expect(caught).toBe(err);
      expect(result.current.session?.id).toBe(SID);
      expect(initialSessionEs.closeCallCount).toBe(1);
      expect(streams(sessionUrl)).toHaveLength(2);
      expect(streams(LLM_STREAM_URL)).toHaveLength(0);
      expect(streams(sessionUrl).at(-1).closeCallCount).toBe(0);
    } finally {
      unmount();
    }
  });
});

describe('useSession watch status polling (#713)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    vi.useFakeTimers();
    vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});

    api.getSession.mockResolvedValue({ id: SID, llm_config: {} });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.savePrefs.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false, path: null, error: null, last_import: null });
    api.getBridgeStatus.mockResolvedValue({});
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
    api.deleteSession.mockResolvedValue({});
    api.createSession.mockResolvedValue({ id: 'new-session-watch', llm_config: {} });
    api.startWatch.mockResolvedValue({ watching: true, path: '/watch/dir', error: null, last_import: null });
    api.stopWatch.mockResolvedValue({ watching: false, path: null, error: null, last_import: null });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  function sessionStreams(sid = SID) {
    return MockEventSource.instances.filter(es => es.url === `/events/${sid}`);
  }

  async function renderAndFlush() {
    const rendered = renderHook(() => useSession());
    await act(async () => {});
    return rendered;
  }

  async function exhaustSessionRetries(sid = SID) {
    for (let i = 0; i < 10; i++) {
      const es = sessionStreams(sid).at(-1);
      act(() => { es.fail(); });
      if (i < 9) {
        await act(async () => { await vi.runOnlyPendingTimersAsync(); });
      }
    }
  }

  it('does not poll /api/watch/status while the session SSE stream is connected, but still updates on mount, SSE event, and start/stop', async () => {
    const { result, unmount } = await renderAndFlush();
    try {
      const es = sessionStreams().at(-1);
      expect(es).toBeTruthy();
      act(() => { es.open(); });

      // One-shot refreshWatchStatus() on mount
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      // No periodic polls while connected
      await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      // Watch status updates via SSE watch_status event (e.g. on import)
      const importStatus = { watching: true, path: '/watch/dir', error: null, last_import: 'gray.csv' };
      act(() => { es.emit('watch_status', importStatus); });
      expect(result.current.watchStatus).toEqual(importStatus);

      // Watch status updates on startWatch / stopWatch
      await act(async () => { await result.current.startWatch('/watch/dir'); });
      expect(result.current.watchStatus).toEqual({
        watching: true, path: '/watch/dir', error: null, last_import: null,
      });

      await act(async () => { await result.current.stopWatch(); });
      expect(result.current.watchStatus).toEqual({
        watching: false, path: null, error: null, last_import: null,
      });

      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);
    } finally {
      unmount();
    }
  });

  it('polls /api/watch/status every 5 s when there is no session', async () => {
    api.getSession.mockResolvedValue(null);
    const { unmount } = await renderAndFlush();
    try {
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(4);
    } finally {
      unmount();
    }
  });

  it('resumes polling when the session stream drops and stops again once reconnected', async () => {
    const { unmount } = await renderAndFlush();
    try {
      const es1 = sessionStreams().at(-1);
      act(() => { es1.open(); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      // Stream drops; advance past 5 s without opening the retry EventSource
      act(() => { es1.fail(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(3);

      // Retry stream connects — polling stops again
      const latestEs = sessionStreams().at(-1);
      act(() => { latestEs.open(); });
      const countAfterOpen = api.getWatchStatus.mock.calls.length;

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(countAfterOpen);
    } finally {
      unmount();
    }
  });

  it('resumes polling after SSE_MAX_RETRIES (sessionStreamDown) and stops after reconnectSSE opens', async () => {
    const { result, unmount } = await renderAndFlush();
    try {
      act(() => { sessionStreams().at(-1).open(); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      await exhaustSessionRetries();
      expect(result.current.sessionStreamDown).toBe(true);

      const countWhenDown = api.getWatchStatus.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(countWhenDown + 3);

      // Manual reconnect: stays polling until the new stream actually opens
      act(() => { result.current.reconnectSSE(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(countWhenDown + 4);

      act(() => { sessionStreams().at(-1).open(); });
      const countAfterReconnect = api.getWatchStatus.mock.calls.length;
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(countAfterReconnect);
    } finally {
      unmount();
    }
  });

  it('resumes polling on deleteSession and stops when a newly created session stream opens', async () => {
    const { result, unmount } = await renderAndFlush();
    try {
      act(() => { sessionStreams().at(-1).open(); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(1);

      await act(async () => { await result.current.deleteSession(); });
      await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(3);

      await act(async () => { await result.current.createSession('u8g', 100); });
      act(() => { sessionStreams('new-session-watch').at(-1).open(); });

      await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
      expect(api.getWatchStatus).toHaveBeenCalledTimes(3);
    } finally {
      unmount();
    }
  });
});

describe('useSession setSignalRange (#698)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    api.getSession.mockResolvedValue({
      id: SID,
      signal_range: 'full',
      code_scale: '10bit',
      code_scale_explicit: true,
      llm_config: {},
    });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false });
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
  });

  it('propagates server rejection without updating session or saving prefs', async () => {
    const err = new Error('10bit code_scale currently requires Full signal range');
    api.setSignalRange.mockRejectedValueOnce(err);

    const { result, unmount } = renderHook(() => useSession());
    try {
      await act(async () => {});
      expect(result.current.session?.signal_range).toBe('full');

      let caught;
      await act(async () => {
        try {
          await result.current.setSignalRange('limited');
        } catch (e) {
          caught = e;
        }
      });

      expect(api.setSignalRange).toHaveBeenCalledWith(SID, 'limited');
      expect(caught).toBe(err);
      expect(result.current.session?.signal_range).toBe('full');
      expect(api.savePrefs).not.toHaveBeenCalled();
    } finally {
      unmount();
    }
  });
});

describe('useSession triggerMeasure (#849)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    api.getSession.mockResolvedValue({ id: SID, llm_config: {} });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false });
    api.getBridgeStatus.mockResolvedValue({});
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
    api.saveBridgeUrl.mockResolvedValue({});
  });

  it('sends the session id and applies the returned session', async () => {
    api.triggerMeasure.mockResolvedValue({
      saved: true,
      label: 'Red',
      session: { id: SID, step: 'color_tuner' },
    });

    const { result, unmount } = renderHook(() => useSession());
    try {
      await act(async () => {});
      await act(async () => {
        await result.current.saveBridgeUrl('http://bridge.test:7070');
      });

      await act(async () => {
        await result.current.triggerMeasure();
      });

      expect(api.triggerMeasure).toHaveBeenCalledWith('http://bridge.test:7070', SID);
      expect(result.current.session?.step).toBe('color_tuner');
    } finally {
      unmount();
    }
  });
});

describe('useSession refreshes save warnings after replies without a session view (#878)', () => {
  const warning = 'Changes were not saved to disk.';

  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    api.getSession.mockResolvedValue({ id: 's1', warnings: [] });
    api.getProfiles.mockResolvedValue([]);
    api.getPrefs.mockResolvedValue({});
    api.getWatchStatus.mockResolvedValue({ watching: false });
    api.getBridgeStatus.mockResolvedValue({});
    api.getAdbStatus.mockResolvedValue({});
    api.getDogegenStatus.mockResolvedValue({ running: false });
  });

  it.each([
    ['saveTvSettings', { stored: false }],
    ['runSuggestedPatches', { results: [] }],
  ])('%s surfaces a failed save and returns the reply', async (method, reply) => {
    const { result, unmount } = renderHook(() => useSession());
    await act(async () => {});
    api[method].mockResolvedValue(reply);
    api.getSession.mockResolvedValue({ id: 's1', warnings: [warning] });

    let returned;
    await act(async () => { returned = await result.current[method]({}); });

    expect(returned).toEqual(reply);
    expect(result.current.session.warnings).toEqual([warning]);
    unmount();
  });

  it('does not report a stored save as failed when only the refresh fails', async () => {
    const { result, unmount } = renderHook(() => useSession());
    await act(async () => {});
    api.saveTvSettings.mockResolvedValue({ stored: true });
    api.getSession.mockRejectedValue(new Error('offline'));

    let returned;
    await act(async () => { returned = await result.current.saveTvSettings({}); });
    expect(returned).toEqual({ stored: true });
    unmount();
  });
});
