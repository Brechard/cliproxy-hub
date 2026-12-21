import { describe, expect, test } from 'bun:test';
import { groupModelsByFamily, modelFamily, sortModelsBy } from '../src/utils/modelOrder';

const sort = (ids: string[]) => sortModelsBy(ids, (id) => id);
const group = (ids: string[]) =>
  groupModelsByFamily(ids, (id) => id).map(({ label, items }) => [label, items]);

describe('model order', () => {
  test('groups Claude models by type, newest version first', () => {
    expect(
      group([
        'claude-sonnet-5-5-high',
        'claude-3-7-sonnet-20250219',
        'claude-fable-5-1',
        'claude-opus-5-5',
        'claude-haiku-4-5-20251001',
        'claude-haiku-5-5',
        'claude-opus-5-6',
        'claude-sonnet-5-5',
        'claude-fable-5-2',
        'claude-opus-5-5-high',
        'claude-opus-4-5-20251101',
        'claude-sonnet-5',
      ])
    ).toEqual([
      ['Fable', ['claude-fable-5-2', 'claude-fable-5-1']],
      ['Haiku', ['claude-haiku-5-5', 'claude-haiku-4-5-20251001']],
      [
        'Opus',
        ['claude-opus-5-6', 'claude-opus-5-5', 'claude-opus-5-5-high', 'claude-opus-4-5-20251101'],
      ],
      [
        'Sonnet',
        [
          'claude-sonnet-5-5',
          'claude-sonnet-5-5-high',
          'claude-sonnet-5',
          'claude-3-7-sonnet-20250219',
        ],
      ],
    ]);
  });

  test('labels keep a vendor that no other family shares', () => {
    expect(
      group(['gpt-6.2-sol', 'gpt-6.1-sol', 'gpt-image-2.6', 'codex-auto-review', 'gpt-6'])
    ).toEqual([
      ['Codex Auto Review', ['codex-auto-review']],
      ['GPT', ['gpt-6']],
      ['Image', ['gpt-image-2.6']],
      ['Sol', ['gpt-6.2-sol', 'gpt-6.1-sol']],
    ]);
  });

  test('compares dotted and multi-digit versions numerically', () => {
    expect(sort(['gemini-2.5-pro', 'gemini-3-pro', 'gemini-3-flash'])).toEqual([
      'gemini-3-flash',
      'gemini-3-pro',
      'gemini-2.5-pro',
    ]);
    expect(sort(['gpt-5.2', 'gpt-5.10', 'gpt-6.2', 'gpt-5.2-codex'])).toEqual([
      'gpt-6.2',
      'gpt-5.10',
      'gpt-5.2',
      'gpt-5.2-codex',
    ]);
  });

  test('handles glued versions and dated snapshots', () => {
    expect(modelFamily('qwen3-coder')).toBe('qwen-coder');
    expect(sort(['qwen2-coder', 'qwen3-coder'])).toEqual(['qwen3-coder', 'qwen2-coder']);
    expect(sort(['claude-3-5-sonnet-20240620', 'claude-3-5-sonnet-20241022'])).toEqual([
      'claude-3-5-sonnet-20241022',
      'claude-3-5-sonnet-20240620',
    ]);
  });

  test('keeps prefixed models in their own groups after the unprefixed ones', () => {
    expect(
      group([
        'Team/claude-opus-5-5',
        'claude-opus-5-5',
        'Team/claude-3-7-sonnet',
        'Team/claude-sonnet-5',
      ])
    ).toEqual([
      ['Opus', ['claude-opus-5-5']],
      ['Team · Opus', ['Team/claude-opus-5-5']],
      ['Team · Sonnet', ['Team/claude-sonnet-5', 'Team/claude-3-7-sonnet']],
    ]);
  });

  test('leaves the input untouched', () => {
    const ids = ['b-1', 'a-1'];
    sort(ids);
    expect(ids).toEqual(['b-1', 'a-1']);
  });
});
