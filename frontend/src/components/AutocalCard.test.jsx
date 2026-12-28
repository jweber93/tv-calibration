import { act, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { AutocalCard } from './AutocalCard';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getPrefs: vi.fn(),
    autocalRun: vi.fn(),
    autocalStop: vi.fn(),
    autocalConfirm: vi.fn(),
    autocalHistory: vi.fn(),
    savePrefs: vi.fn(),
  },
}));

class MockEventSource {
  constructor(url) {
    this.url = url;
    this.listeners = {};
    MockEventSource.instances.push(this);
  }
  addEventListener(type, cb) {
    (this.listeners[type] ||= []).push(cb);
  }
  close() {}
  emit(type, data) {
    (this.listeners[type] || []).forEach(cb => cb({ data: JSON.stringify(data) }));
  }
  open() { this.onopen?.({}); }
  fail() { this.onerror?.({}); }
}
MockEventSource.instances = [];

const sid = 'test-session-123';

describe('AutocalCard', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    MockEventSource.instances = [];
    globalThis.EventSource = MockEventSource;
    api.getPrefs.mockResolvedValue({ autocal: { apply_mode: 'manual', max_iterations: 8 } });
    api.autocalRun.mockResolvedValue({ status: 'running' });
    api.autocalStop.mockResolvedValue({ status: 'stopping' });
    api.autocalConfirm.mockResolvedValue({ status: 'confirmed' });
    api.autocalHistory.mockResolvedValue({ available: false, running: true });
    api.savePrefs.mockResolvedValue({ ok: true });
  });

  it('renders one status card per colour, all pending before a run', async () => {
    render(<AutocalCard sid={sid} colours={['Red', 'Green']} />);
    expect(await screen.findByText('Red')).toBeInTheDocument();
    expect(screen.getByText('Green')).toBeInTheDocument();
    expect(screen.getAllByText('Not started')).toHaveLength(2);
  });

  it('clicking Start Autocal calls autocalRun with the selected colours and apply mode', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));

    expect(api.autocalRun).toHaveBeenCalledWith(sid, { colours: ['Red'], apply_mode: 'manual', max_iterations: 8 });
    expect(await screen.findByText('Stop')).toBeInTheDocument();
  });

  it.each(['resolve', 'reject'])('ignores a late %s from the previous run (#860)', async (outcome) => {
    let settle;
    api.autocalRun.mockImplementationOnce(() => new Promise((resolve, reject) => {
      settle = outcome === 'resolve' ? resolve : () => reject(new Error('stale failure'));
    }));
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    act(() => { MockEventSource.instances[0].emit('autocal_done', {}); });
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');
    api.autocalHistory.mockClear();

    await act(async () => { settle({ status: 'running' }); });

    expect(screen.getByText('Stop')).toBeInTheDocument();
    expect(screen.queryByText('stale failure')).not.toBeInTheDocument();
    expect(api.autocalHistory).not.toHaveBeenCalled();
  });

  it.each(['autocalStop', 'autocalHistory'])('ignores a late %s reply to Stop from the previous run (#860)', async (slow) => {
    let settle;
    const reply = new Promise((resolve) => { settle = resolve; });
    api.autocalStop.mockResolvedValue({ status: 'not_running' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');
    api[slow].mockImplementationOnce(() => reply);
    await userEvent.click(screen.getByText('Stop'));
    act(() => { MockEventSource.instances[0].emit('autocal_done', {}); });
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    await act(async () => { settle({ status: 'not_running', available: false, running: true }); });

    expect(screen.getByText('Stop')).toBeInTheDocument();
    expect(screen.queryByText('Autocal is not running.')).not.toBeInTheDocument();
  });

  it('updates a colour to "Measuring…" and shows ΔE on autocal_iteration', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_iteration', {
        colour: 'Red', control: 'Hue', iteration: 1, error: 0.05, delta_e: 4.2,
        apply_ok: true, apply_message: 'Raise Hue to 3', requires_user_action: false,
      });
    });

    expect(await screen.findByText('Measuring…')).toBeInTheDocument();
    expect(screen.getByText('ΔE 4.20')).toBeInTheDocument();
  });

  it('asks for the right patch when autocal_waiting carries a message', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    act(() => {
      MockEventSource.instances[0].emit('autocal_waiting', {
        colour: 'Red', iteration: 0, message: 'Reading looks like Green, not Red', wait_id: 'w-patch-1',
      });
    });

    expect(await screen.findByText(/looks like Green/)).toBeInTheDocument();
    await userEvent.click(screen.getByText('Patch is on screen — Remeasure'));
    expect(api.autocalConfirm).toHaveBeenCalledWith(sid, 'w-patch-1');
  });

  it('clears the waiting badge when a stopped run ends', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => { es.emit('autocal_waiting', { colour: 'Red', iteration: 0, message: 'Show Red' }); });
    expect(await screen.findByText('Waiting on you')).toBeInTheDocument();
    act(() => { es.emit('autocal_done', { cancelled: true }); });

    expect(screen.queryByText('Waiting on you')).not.toBeInTheDocument();
    expect(screen.getByText('Not started')).toBeInTheDocument();
  });

  it('shows the confirmation banner on autocal_waiting and clears it after confirm', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_iteration', {
        colour: 'Red', control: 'Saturation', iteration: 1, error: 0.01, delta_e: 5.0,
        apply_ok: true, apply_message: 'Raise Saturation to 4', requires_user_action: true,
      });
      es.emit('autocal_waiting', { colour: 'Red', iteration: 1, wait_id: 'w-manual-1' });
    });

    expect(await screen.findByText('Waiting on you')).toBeInTheDocument();
    const confirmBtn = screen.getByText('I made the change — Remeasure');
    await userEvent.click(confirmBtn);

    expect(api.autocalConfirm).toHaveBeenCalledWith(sid, 'w-manual-1');
  });

  it('does not clear a newer pause when an older confirm resolves', async () => {
    let resolveConfirm;
    api.autocalConfirm.mockImplementation(() => new Promise(r => { resolveConfirm = r; }));
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');
    const es = MockEventSource.instances[0];
    act(() => { es.emit('autocal_waiting', { colour: 'Red', iteration: 1, wait_id: 'w-old' }); });
    await userEvent.click(await screen.findByText('I made the change — Remeasure'));
    expect(api.autocalConfirm).toHaveBeenCalledWith(sid, 'w-old');
    // A newer pause arrives before the old confirm response returns.
    act(() => { es.emit('autocal_waiting', { colour: 'Red', iteration: 2, wait_id: 'w-new' }); });
    await act(async () => { resolveConfirm({ status: 'confirmed' }); });
    expect(await screen.findByText('Waiting on you')).toBeInTheDocument();
    await userEvent.click(screen.getByText('I made the change — Remeasure'));
    expect(api.autocalConfirm).toHaveBeenLastCalledWith(sid, 'w-new');
  });

  it('keeps the waiting banner on a not_waiting response', async () => {
    let resolveConfirm;
    api.autocalConfirm.mockImplementation(() => new Promise(r => { resolveConfirm = r; }));
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');
    const es = MockEventSource.instances[0];
    act(() => { es.emit('autocal_waiting', { colour: 'Red', iteration: 1, wait_id: 'w-stale' }); });
    await userEvent.click(await screen.findByText('I made the change — Remeasure'));
    expect(api.autocalConfirm).toHaveBeenCalledWith(sid, 'w-stale');
    await act(async () => { resolveConfirm({ status: 'not_waiting' }); });
    expect(await screen.findByText('I made the change — Remeasure')).toBeInTheDocument();
  });

  it('shows every actionable instruction for the waiting iteration', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_iteration', {
        colour: 'Red', control: 'Hue', iteration: 1, error: 0.05, delta_e: 4.2,
        apply_ok: true, apply_message: 'Red: Raise Hue to 3', requires_user_action: true,
      });
      es.emit('autocal_iteration', {
        colour: 'Red', control: 'Saturation', iteration: 1, error: -0.01, delta_e: 4.2,
        apply_ok: true, apply_message: 'Red: Lower Saturation to 3', requires_user_action: true,
      });
      es.emit('autocal_iteration', {
        colour: 'Red', control: 'Brightness', iteration: 1, error: 0, delta_e: 4.2,
        apply_ok: true, apply_message: 'Red Brightness: no change needed (within deadband)', requires_user_action: false,
      });
      es.emit('autocal_waiting', { colour: 'Red', iteration: 1 });
    });

    expect(await screen.findByText('Waiting on you')).toBeInTheDocument();
    expect(screen.getByText('Red: Raise Hue to 3')).toBeInTheDocument();
    expect(screen.getByText('Red: Lower Saturation to 3')).toBeInTheDocument();
    expect(screen.queryByText(/no change needed/)).not.toBeInTheDocument();
  });

  it('marks a colour converged on autocal_colour_done', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_colour_done', { colour: 'Red', converged: true, reason: 'quality gate met', delta_e: 1.2, iterations: 3 });
    });

    expect(await screen.findByText('Converged')).toBeInTheDocument();
  });

  it('shows a finished message and resets to Start Autocal on autocal_done', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_done', { cancelled: false });
    });

    expect(await screen.findByText('Autocal run finished.')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();
  });

  it('clicking Stop calls autocalStop', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await userEvent.click(await screen.findByText('Stop'));

    expect(api.autocalStop).toHaveBeenCalledWith(sid);
  });

  it('switching apply mode to ADB persists the preference', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('ADB (auto)'));

    expect(api.savePrefs).toHaveBeenCalledWith({ autocal_apply_mode: 'adb' });
  });

  it('shows a distinct "stopped" message when autocal_done reports cancelled', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_done', { cancelled: true });
    });

    expect(await screen.findByText('Autocal run stopped.')).toBeInTheDocument();
  });

  it('disables the confirm button and shows a loading label while confirming', async () => {
    let resolveConfirm;
    api.autocalConfirm.mockImplementation(() => new Promise(r => { resolveConfirm = r; }));

    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_waiting', { colour: 'Red', iteration: 1 });
    });
    const confirmBtn = await screen.findByText('I made the change — Remeasure');
    await userEvent.click(confirmBtn);

    expect(await screen.findByText('Confirming…')).toBeDisabled();
    resolveConfirm({ status: 'confirmed' });
  });

  it('does not reset an in-progress colour when the parent passes a new colours array with the same content', async () => {
    const { rerender } = render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_colour_done', { colour: 'Red', converged: true, reason: 'quality gate met', delta_e: 1.2, iterations: 3 });
      es.emit('autocal_done', { cancelled: false });
    });
    expect(await screen.findByText('Converged')).toBeInTheDocument();

    // Simulate the parent (ColorTuner) re-rendering with a fresh array of the
    // same colour names — a new reference, but the same content.
    rerender(<AutocalCard sid={sid} colours={['Red']} />);

    expect(screen.getByText('Converged')).toBeInTheDocument();
  });

  it('subscribes before the run POST resolves', async () => {
    let resolveRun;
    api.autocalRun.mockImplementation(() => new Promise(resolve => { resolveRun = resolve; }));
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    fireEvent.click(screen.getByText('Start Autocal'));
    await act(async () => {});
    try {
      expect(MockEventSource.instances).toHaveLength(1);
      expect(api.autocalRun).toHaveBeenCalledWith(sid, { colours: ['Red'], apply_mode: 'manual', max_iterations: 8 });
    } finally {
      resolveRun?.({ status: 'running' });
      await act(async () => {});
    }
  });

  it('ignores previous history while the run POST is pending', async () => {
    let resolveRun;
    api.autocalRun.mockImplementation(() => new Promise(resolve => { resolveRun = resolve; }));
    api.autocalHistory.mockResolvedValue({ available: true, error: 'previous run failed' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    fireEvent.click(screen.getByText('Start Autocal'));
    await act(async () => {});
    try {
      const es = MockEventSource.instances[0];
      act(() => { es.open(); });
      await act(async () => {});
      expect(screen.getByText('Stop')).toBeInTheDocument();
      expect(screen.queryByText('previous run failed')).not.toBeInTheDocument();
      expect(api.autocalHistory).not.toHaveBeenCalled();
    } finally {
      resolveRun?.({ status: 'running' });
      await act(async () => {});
    }
  });

  it('keeps running when Stop reports not_running before the run POST resolves', async () => {
    let resolveRun;
    api.autocalRun.mockImplementation(() => new Promise(resolve => { resolveRun = resolve; }));
    api.autocalStop.mockResolvedValue({ status: 'not_running' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    fireEvent.click(screen.getByText('Start Autocal'));
    await act(async () => {});
    try {
      fireEvent.click(screen.getByText('Stop'));
      await act(async () => {});
      expect(screen.getByText('Stop')).toBeInTheDocument();
      expect(screen.queryByText('Autocal is not running.')).not.toBeInTheDocument();
    } finally {
      resolveRun?.({ status: 'running' });
      await act(async () => {});
    }
  });

  it('clears running and shows a message when Stop reports not_running', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    api.autocalStop.mockResolvedValue({ status: 'not_running' });
    api.autocalHistory.mockResolvedValue({ available: false, running: false });
    await userEvent.click(screen.getByText('Stop'));

    expect(await screen.findByText('Autocal is not running.')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();
  });

  it('reconciles a recorded run and resets badges when Stop reports not_running', async () => {
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));
    await screen.findByText('Stop');

    const es = MockEventSource.instances[0];
    act(() => {
      es.emit('autocal_waiting', { colour: 'Red', iteration: 0, message: 'Show Red', wait_id: 'w-stop' });
    });
    expect(await screen.findByText('Waiting on you')).toBeInTheDocument();

    api.autocalStop.mockResolvedValue({ status: 'not_running' });
    api.autocalHistory.mockResolvedValue({
      available: true, running: false, cancelled: false, colours: {},
    });
    await userEvent.click(screen.getByText('Stop'));

    expect(await screen.findByText('Autocal run finished.')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();
    expect(screen.getByText('Not started')).toBeInTheDocument();
    expect(screen.queryByText('Waiting on you')).not.toBeInTheDocument();
    expect(screen.queryByText('Autocal is not running.')).not.toBeInTheDocument();
  });

  it('shows a recorded error when history reconciliation finds a failed run', async () => {
    api.autocalHistory.mockResolvedValue({ available: true, error: '400: ZRO Bridge URL not configured' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));

    expect(await screen.findByText('400: ZRO Bridge URL not configured')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();
  });

  it('ignores previous history on a second run while its POST is pending', async () => {
    api.autocalHistory.mockResolvedValue({ available: true, error: 'previous run failed' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));

    expect(await screen.findByText('previous run failed')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();

    let resolveRun;
    api.autocalRun.mockImplementation(() => new Promise(resolve => { resolveRun = resolve; }));
    api.autocalHistory.mockClear();
    fireEvent.click(screen.getByText('Start Autocal'));
    await act(async () => {});
    try {
      const es = MockEventSource.instances.at(-1);
      act(() => { es.open(); });
      await act(async () => {});
      expect(screen.getByText('Stop')).toBeInTheDocument();
      expect(screen.queryByText('previous run failed')).not.toBeInTheDocument();
      expect(api.autocalHistory).not.toHaveBeenCalled();
    } finally {
      api.autocalHistory.mockResolvedValue({ available: false, running: true });
      resolveRun?.({ status: 'running' });
      await act(async () => {});
    }
  });

  it('keeps running on a second run when Stop reports not_running before the POST resolves', async () => {
    api.autocalHistory.mockResolvedValue({ available: true, error: 'previous run failed' });
    render(<AutocalCard sid={sid} colours={['Red']} />);
    await screen.findByText('Not started');
    await userEvent.click(screen.getByText('Start Autocal'));

    expect(await screen.findByText('previous run failed')).toBeInTheDocument();
    expect(screen.getByText('Start Autocal')).toBeInTheDocument();

    let resolveRun;
    api.autocalRun.mockImplementation(() => new Promise(resolve => { resolveRun = resolve; }));
    api.autocalStop.mockResolvedValue({ status: 'not_running' });
    fireEvent.click(screen.getByText('Start Autocal'));
    await act(async () => {});
    try {
      fireEvent.click(screen.getByText('Stop'));
      await act(async () => {});
      expect(screen.getByText('Stop')).toBeInTheDocument();
      expect(screen.queryByText('Autocal is not running.')).not.toBeInTheDocument();
    } finally {
      api.autocalHistory.mockResolvedValue({ available: false, running: true });
      resolveRun?.({ status: 'running' });
      await act(async () => {});
    }
  });

  it('reconnects after 12 open-then-drop cycles (#728)', async () => {
    vi.useFakeTimers();
    try {
      render(<AutocalCard sid={sid} colours={['Red']} />);
      await act(async () => {});
      fireEvent.click(screen.getByText('Start Autocal'));
      await act(async () => {});

      for (let i = 0; i < 12; i++) {
        const es = MockEventSource.instances.at(-1);
        act(() => {
          es.open();
          es.fail();
        });
        await act(async () => { await vi.runOnlyPendingTimersAsync(); });
      }
      expect(MockEventSource.instances).toHaveLength(13);
    } finally {
      vi.useRealTimers();
    }
  });

  it('gives up after consecutive failures and offers a reconnect action (#728)', async () => {
    vi.useFakeTimers();
    try {
      render(<AutocalCard sid={sid} colours={['Red']} />);
      await act(async () => {});
      fireEvent.click(screen.getByText('Start Autocal'));
      await act(async () => {});

      for (let i = 0; i < 10; i++) {
        const es = MockEventSource.instances.at(-1);
        act(() => { es.fail(); });
        if (i < 9) {
          await act(async () => { await vi.runOnlyPendingTimersAsync(); });
        }
      }
      expect(MockEventSource.instances).toHaveLength(5);
      expect(screen.getByText(/disconnected/)).toBeInTheDocument();
      fireEvent.click(screen.getByText('Reconnect stream'));
      await act(async () => {});
      expect(MockEventSource.instances).toHaveLength(6);
    } finally {
      vi.useRealTimers();
    }
  });

  async function disconnectStream() {
    for (let i = 0; i < 5; i++) {
      const es = MockEventSource.instances.at(-1);
      act(() => { es.fail(); });
      if (i < 4) {
        await act(async () => { await vi.runOnlyPendingTimersAsync(); });
      }
    }
    expect(screen.getByText(/disconnected/)).toBeInTheDocument();
  }

  it('clears running when reconnecting after the run finished while disconnected', async () => {
    vi.useFakeTimers();
    try {
      render(<AutocalCard sid={sid} colours={['Red']} />);
      await act(async () => {});
      fireEvent.click(screen.getByText('Start Autocal'));
      await act(async () => {});
      const runningEs = MockEventSource.instances.at(-1);
      act(() => {
        runningEs.emit('autocal_waiting', { colour: 'Red', iteration: 0, message: 'Show Red', wait_id: 'w-reconnect' });
      });
      await disconnectStream();

      api.autocalHistory.mockResolvedValue({
        available: true, running: false, cancelled: false, colours: {},
      });
      fireEvent.click(screen.getByText('Reconnect stream'));
      await act(async () => {});
      const es = MockEventSource.instances.at(-1);
      await act(async () => { es.open(); await Promise.resolve(); });

      expect(screen.getByText('Start Autocal')).toBeInTheDocument();
      expect(screen.getByText('Autocal run finished.')).toBeInTheDocument();
      expect(screen.getByText('Not started')).toBeInTheDocument();
      expect(screen.queryByText('Waiting on you')).not.toBeInTheDocument();
      expect(screen.queryByText('Stop')).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it('clears running when reconnecting and no run is active or recorded', async () => {
    vi.useFakeTimers();
    try {
      render(<AutocalCard sid={sid} colours={['Red']} />);
      await act(async () => {});
      fireEvent.click(screen.getByText('Start Autocal'));
      await act(async () => {});
      await disconnectStream();

      api.autocalHistory.mockResolvedValue({ available: false, running: false });
      fireEvent.click(screen.getByText('Reconnect stream'));
      await act(async () => {});
      const es = MockEventSource.instances.at(-1);
      await act(async () => { es.open(); await Promise.resolve(); });

      expect(screen.getByText('Start Autocal')).toBeInTheDocument();
      expect(screen.queryByText('Stop')).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
