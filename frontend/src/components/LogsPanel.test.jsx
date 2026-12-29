import { render, screen, act } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { LogsPanel } from './LogsPanel';

describe('LogsPanel SSE lifecycle', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('does not open EventSource until the panel is open and closes it on collapse', async () => {
    const instances = [];
    class MockEventSource {
      constructor(url) {
        this.url = url;
        this.closed = false;
        this.onopen = null;
        this.onmessage = null;
        this.onerror = null;
        instances.push(this);
      }
      close() {
        this.closed = true;
      }
    }
    vi.stubGlobal('EventSource', MockEventSource);
    window.HTMLElement.prototype.scrollIntoView = vi.fn();

    render(<LogsPanel />);
    expect(instances).toHaveLength(0);

    await userEvent.click(screen.getByText('SERVER LOGS'));
    expect(instances).toHaveLength(1);
    expect(instances[0].url).toBe('/api/logs/stream');

    act(() => {
      instances[0].onopen();
      instances[0].onmessage({ data: JSON.stringify('INFO hello') });
    });
    expect(screen.getByText('INFO hello')).toBeInTheDocument();

    await userEvent.click(screen.getByText('SERVER LOGS'));
    expect(instances[0].closed).toBe(true);

    await userEvent.click(screen.getByText('SERVER LOGS'));
    expect(instances).toHaveLength(2);
    expect(screen.getByText('INFO hello')).toBeInTheDocument();
  });
});
