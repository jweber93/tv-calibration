import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { describe, it, expect, vi } from 'vitest';
import { TvSettingsInput } from './TvSettingsInput';

async function save(reply) {
  render(<TvSettingsInput onSave={vi.fn().mockResolvedValue(reply)} />);
  await userEvent.click(screen.getByRole('button', { name: /Current TV Settings/ }));
  await userEvent.click(screen.getByRole('button', { name: 'Save Settings' }));
}

describe('TvSettingsInput', () => {
  it('confirms a stored save', async () => {
    await save({ stored: true });
    expect(await screen.findByText('Saved')).toBeInTheDocument();
  });

  it('reports a save that did not reach disk instead of "Saved" (#878)', async () => {
    await save({ stored: false });
    expect(await screen.findByText(/Not saved to disk/)).toBeInTheDocument();
    expect(screen.queryByText('Saved')).not.toBeInTheDocument();
  });
});
