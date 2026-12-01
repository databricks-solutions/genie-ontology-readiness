// @vitest-environment jsdom
import { fireEvent, render, screen, within } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import ModelPickerModal from '../src/components/ModelPickerModal';

it('keeps unknown licensing visible and selectable in its own section', () => {
  const onSelect = vi.fn();
  render(<ModelPickerModal
    models={[
      { id: 'known', label: 'Known model', provider: 'Provider', family: 'Known', open_source: false },
      { id: 'open', label: 'Open model', provider: 'Provider', family: 'Open', open_source: true },
      { id: 'custom-gpt', label: 'Custom model', provider: 'Custom / unknown',
        family: 'Custom / unknown', open_source: null },
    ]}
    value="known" onSelect={onSelect} onClose={vi.fn()}
  />);
  const section = (title: string) => screen.getByText(title, { selector: 'h4' }).parentElement!;
  expect(within(section('Proprietary')).queryByText('Custom model')).toBeNull();
  expect(within(section('Open source')).queryByText('Custom model')).toBeNull();
  fireEvent.click(within(section('Custom / unknown licensing')).getByRole('button', { name: /Custom model/ }));
  expect(onSelect).toHaveBeenCalledWith('custom-gpt');
});
