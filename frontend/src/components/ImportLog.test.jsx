import { render, screen } from '@testing-library/react';
import { describe, it, expect } from 'vitest';
import { ImportLog } from './ImportLog';

describe('ImportLog', () => {
  it('renders ABL and import warnings together', () => {
    render(
      <ImportLog
        imports={[
          {
            filename: 'log.csv',
            total_rows: 2,
            timestamp: '2026-12-25T04:00:00Z',
            buckets_populated: { pre_measurements: 2 },
            abl_warnings: ['ABL warning'],
            import_warnings: ['Conflicting ZRO date conventions; skipped 1 row(s).'],
          },
        ]}
      />,
    );

    expect(screen.getByText('⚠ ABL warning')).toBeInTheDocument();
    expect(screen.getByText(/skipped 1 row/)).toBeInTheDocument();
  });

  it('renders the empty state when there are no imports', () => {
    render(<ImportLog imports={[]} />);
    expect(screen.getByText('No imports yet.')).toBeInTheDocument();
  });
});
