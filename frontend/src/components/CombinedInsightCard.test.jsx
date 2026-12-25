import { describe, expect, it } from 'vitest';
import { render, screen } from '@testing-library/react';
import { CombinedInsightCard } from './CombinedInsightCard';

describe('CombinedInsightCard', () => {
  it('renders the insight card it wraps', () => {
    render(<CombinedInsightCard error="LLM unreachable" onDismiss={() => {}} />);
    expect(screen.getByText(/LLM unreachable/)).toBeInTheDocument();
  });
});
