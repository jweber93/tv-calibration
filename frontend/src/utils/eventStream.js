/**
 * Open an EventSource that reconnects with backoff, and return a function that
 * closes it for good.
 *
 * `events` maps event names to listeners. A successful open resets the backoff
 * (#728). Each drop calls `onRetry(delayMs, err)`, or `onGiveUp()` once
 * `maxRetries` connections in a row have failed. Nothing fires after close.
 */
export function openEventStream(url, {
  events, onOpen, onRetry, onGiveUp, maxRetries, retryDelayMs, maxRetryDelayMs = retryDelayMs,
}) {
  let source = null;
  let timer = null;
  let closed = false;
  let failures = 0;
  let delay = retryDelayMs;

  function connect() {
    const es = new EventSource(url);
    source = es;
    es.onopen = () => {
      if (closed) return;
      failures = 0;
      delay = retryDelayMs;
      onOpen?.();
    };
    for (const [name, listener] of Object.entries(events)) {
      es.addEventListener(name, listener);
    }
    es.onerror = err => {
      es.close();
      if (closed) return;
      failures++;
      if (failures >= maxRetries) {
        onGiveUp?.();
        return;
      }
      onRetry?.(delay, err);
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, maxRetryDelayMs);
    };
  }

  connect();

  return () => {
    closed = true;
    clearTimeout(timer);
    source.close();
  };
}
