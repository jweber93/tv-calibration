import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { ComparisonPage } from './ComparisonPage';
import { api } from '../api/client';

vi.mock('../api/client', () => ({
  api: {
    getReportHistory: vi.fn(),
    getCompare: vi.fn(),
    getCompareDeltaSummary: vi.fn(),
    downloadComparePdf: vi.fn(),
  },
}));

const profiles = [{ key: 'u8g', name: 'Hisense U8G' }];
const history = {
  tv_key: 'u8g',
  sessions: [
    {
      session_id: 'same-session',
      date: '2026-03-15T10:00:00+00:00',
      mode: 'SDR',
      is_baseline: true,
    },
    {
      session_id: 'same-session',
      date: '2026-03-15T10:00:00+00:00',
      mode: 'SDR',
      is_baseline: false,
    },
    {
      session_id: 'same-session',
      date: '2026-03-16T10:00:00+00:00',
      mode: 'HDR10',
      is_baseline: false,
    },
  ],
};

function setup() {
  api.getReportHistory.mockResolvedValue(history);
  api.getCompare.mockResolvedValue(null);
  return render(<ComparisonPage profiles={profiles} />);
}

describe('ComparisonPage', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('gives each history entry a unique option value and requests the selected mode snapshot', async () => {
    const user = userEvent.setup();
    setup();

    const selectors = screen.getAllByRole('combobox');
    await user.selectOptions(selectors[0], 'u8g');
    await screen.findAllByRole('option', { name: /HDR10/ });

    const options = Array.from(selectors[1].options).slice(1).map(o => o.value);
    expect(options).toHaveLength(3);
    expect(new Set(options).size).toBe(options.length);
    expect(options).toEqual([
      'baseline:same-session:SDR',
      'session:same-session:SDR',
      'session:same-session:HDR10',
    ]);

    await user.selectOptions(selectors[1], 'baseline:same-session:SDR');
    await user.selectOptions(selectors[2], 'session:same-session:HDR10');
    await user.click(screen.getByRole('button', { name: 'Compare' }));

    expect(api.getCompare).toHaveBeenCalledWith(
      'same-session',
      'same-session',
      undefined,
      'SDR',
      'HDR10',
    );
  });
});
