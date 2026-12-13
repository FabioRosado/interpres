import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/preact';
import type { ChunkInfo, ChunkOverview, ReviewProjectCatalog } from '../app/types';
import { ChunkNavigator } from '../components/ChunkNavigator';

afterEach(cleanup);

const catalog: ReviewProjectCatalog = {
  default_project_id: 'chrysostom-homilies',
  projects: [{
    id: 'chrysostom-homilies', title: 'Chrysostom Homilies', path: '', books: [1],
    task_type: 'modernization', source_label: 'Historical English', target_label: 'Modern English',
  }],
};

function chunk(chunkId: string, overrides: Partial<ChunkInfo> = {}): ChunkInfo {
  return {
    book: 1, chunk_id: chunkId, pl_start: null, pl_end: null, pages: [], source_unit_count: 1,
    final_status: 'human_review', witness_quorum: null, witness_mode: null,
    automatic_acceptance_allowed: false,
    counts: { witness_disagreements: null, deterministic_findings: 1, prosecutor_findings: 0, adjudicator_edits: 0, unresolved_human_review: 0 },
    navigation: { previous: null, next: null },
    ...overrides,
  };
}

function renderNavigator(chunks: ChunkInfo[], currentChunkId: string | null = null, onSelectChunk = vi.fn()) {
  const overview: ChunkOverview = { review_schema_version: '1', book: 1, profile: 'default', chunks, artifact_errors: [] };
  return { ...render(
    <ChunkNavigator
      projectCatalog={catalog}
      selectedProjectId="chrysostom-homilies"
      selectedBook={1}
      overview={overview}
      currentChunkId={currentChunkId}
      onSelectChunk={onSelectChunk}
      onSelectProject={vi.fn()}
      onSelectBook={vi.fn()}
    />,
  ), onSelectChunk };
}

describe('ChunkNavigator', () => {
  it('shows parseable homily and section labels while retaining the complete searchable ID and review summary', () => {
    const id = 'book01-homily-001-section-002--homily-001-section-002-03667aecbb';
    const { onSelectChunk } = renderNavigator([
      chunk(id, { pl_start: 'PG 57, 13', pl_end: 'PG 57, 15', editorial: { revision_count: 2, state: 'draft', based_on_current_machine_final: true } }),
    ], id);

    expect(screen.getByText('Homily 1 · Section 2')).toBeTruthy();
    expect(screen.queryByText(id)).toBeNull();
    expect(screen.getByRole('button', { name: /Homily 1/ }).getAttribute('title')).toBe(id);
    expect(screen.getByText('PL PG 57, 13–PG 57, 15 · Human Review')).toBeTruthy();
    expect(screen.getByTitle('2 editorial revisions')).toBeTruthy();
    expect(screen.getByText('1', { selector: '.chunk-issue-count' })).toBeTruthy();
    expect(screen.getByRole('button', { name: new RegExp('Homily 1') }).getAttribute('aria-pressed')).toBe('true');

    fireEvent.input(screen.getByLabelText('Find a chunk'), { target: { value: '03667aecbb' } });
    const button = screen.getByRole('button', { name: new RegExp('Homily 1') });
    fireEvent.click(button);
    expect(onSelectChunk).toHaveBeenCalledWith(id);
  });

  it('uses the full ID for irregular identifiers and handles missing page markers and no search matches', () => {
    const id = 'legacy/unparsed-chunk-id';
    renderNavigator([chunk(id)]);
    const button = screen.getByRole('button', { name: new RegExp('legacy') });
    expect(button.textContent).toContain(id);
    expect(button.textContent).toContain('PL —–—');

    fireEvent.input(screen.getByLabelText('Find a chunk'), { target: { value: 'does-not-exist' } });
    expect(screen.getByText('No chunks match this search.')).toBeTruthy();
  });

  it('disambiguates duplicate homily and section labels and lets each full ID be selected independently', () => {
    const firstId = 'book01-homily-001-section-002--record-first';
    const secondId = 'book01-homily-001-section-002--record-second';
    const { onSelectChunk } = renderNavigator([chunk(firstId), chunk(secondId)]);

    const firstButton = screen.getByRole('button', { name: new RegExp(firstId) });
    const secondButton = screen.getByRole('button', { name: new RegExp(secondId) });
    expect(firstButton.textContent).toContain(`Homily 1 · Section 2 · ${firstId}`);
    expect(secondButton.textContent).toContain(`Homily 1 · Section 2 · ${secondId}`);
    expect(secondButton.querySelector('.chunk-id')).toBeNull();
    expect(secondButton.getAttribute('title')).toBe(secondId);

    fireEvent.input(screen.getByLabelText('Find a chunk'), { target: { value: 'record-second' } });
    const matchingButton = screen.getByRole('button', { name: new RegExp(secondId) });
    fireEvent.click(matchingButton);
    expect(onSelectChunk).toHaveBeenCalledWith(secondId);
  });

  it('shows an empty-list message when the selected book has no chunks', () => {
    renderNavigator([]);
    expect(screen.getByText('No chunks are available.')).toBeTruthy();
  });

  it('keeps all 1,334 chunks in native tab order with first and last controls reachable', () => {
    const chunks = Array.from({ length: 1334 }, (_, index) => chunk(
      `book01-homily-${String(Math.floor(index / 20) + 1).padStart(3, '0')}-section-${String((index % 20) + 1).padStart(3, '0')}--record-${index}`,
    ));
    const selectedId = chunks[1333].chunk_id;
    const { container } = renderNavigator(chunks, selectedId);
    const buttons = container.querySelectorAll('.chunk-link');

    expect(buttons).toHaveLength(1334);
    expect(buttons[0].getAttribute('tabindex')).toBeNull();
    expect(buttons[1333].getAttribute('tabindex')).toBeNull();
    expect(buttons[1333].getAttribute('aria-pressed')).toBe('true');
    expect(container.querySelector('.chunk-list')?.getAttribute('aria-describedby')).toBe('chunk-list-keyboard-help');
    expect(screen.getByText('Use Tab to move through chunks and Enter or Space to select one.')).toBeTruthy();
    expect(buttons[0].compareDocumentPosition(buttons[1333]) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});
