import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { openEventStream } from './eventStream';

describe('openEventStream', () => {
  let sources;

  beforeEach(() => {
    sources = [];
    vi.useFakeTimers();
    vi.stubGlobal('EventSource', class {
      constructor(url) {
        this.url = url;
        this.listeners = {};
        this.close = vi.fn();
        sources.push(this);
      }
      addEventListener(name, listener) { this.listeners[name] = listener; }
    });
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  function open(opts = {}) {
    const calls = { onOpen: vi.fn(), onRetry: vi.fn(), onGiveUp: vi.fn() };
    const close = openEventStream('/stream', {
      events: {}, maxRetries: 10, retryDelayMs: 1000, ...calls, ...opts,
    });
    return { ...calls, close };
  }

  // Fail the live source, then wait out the backoff it asked for.
  function dropAndRetry(onRetry) {
    sources.at(-1).onerror();
    const [delay] = onRetry.mock.lastCall;
    const before = sources.length;
    vi.advanceTimersByTime(delay - 1);
    expect(sources).toHaveLength(before);
    vi.advanceTimersByTime(1);
    expect(sources).toHaveLength(before + 1);
    return delay;
  }

  it('doubles the delay up to the cap and starts over after an open', () => {
    const { onRetry } = open({ maxRetryDelayMs: 3000 });
    expect([1, 2, 3, 4].map(() => dropAndRetry(onRetry))).toEqual([1000, 2000, 3000, 3000]);
    sources.at(-1).onopen();
    expect(dropAndRetry(onRetry)).toBe(1000);
  });

  it('keeps a constant delay when no cap is given', () => {
    const { onRetry } = open();
    expect([1, 2, 3].map(() => dropAndRetry(onRetry))).toEqual([1000, 1000, 1000]);
  });

  it('gives up after maxRetries failures in a row', () => {
    const { onRetry, onGiveUp } = open({ maxRetries: 2 });
    dropAndRetry(onRetry);
    expect(onGiveUp).not.toHaveBeenCalled();
    sources.at(-1).onerror();
    expect(onGiveUp).toHaveBeenCalledOnce();
    expect(onRetry).toHaveBeenCalledOnce();
    vi.runAllTimers();
    expect(sources).toHaveLength(2);
  });

  it('attaches the listeners again on every reconnect', () => {
    const tick = vi.fn();
    const { onRetry } = open({ events: { tick } });
    dropAndRetry(onRetry);
    expect(sources.map(es => es.listeners.tick)).toEqual([tick, tick]);
  });

  it('cancels a pending retry when closed', () => {
    const { close } = open();
    sources[0].onerror();
    close();
    vi.runAllTimers();
    expect(sources).toHaveLength(1);
  });

  it('ignores late open and error events after close', () => {
    const { close, onOpen, onRetry, onGiveUp } = open({ maxRetries: 1 });
    close();
    expect(sources[0].close).toHaveBeenCalled();
    sources[0].onopen();
    sources[0].onerror();
    vi.runAllTimers();
    expect(onOpen).not.toHaveBeenCalled();
    expect(onRetry).not.toHaveBeenCalled();
    expect(onGiveUp).not.toHaveBeenCalled();
    expect(sources).toHaveLength(1);
  });
});
