import { describe, expect, test } from 'bun:test';
import { sortModelsBy } from '../src/utils/modelOrder';

const sort = (ids: string[]) => sortModelsBy(ids, (id) => id);

describe('model order', () => {
  test('groups Claude families with the newest version first', () => {
    expect(
      sort([
        'claude-sonnet-5-5-high',
        'claude-fable-5-1',
        'claude-opus-5-5',
        'claude-haiku-5-5',
        'claude-opus-5-6',
        'claude-sonnet-5-5',
        'claude-fable-5-2',
        'claude-opus-5-5-high',
      ])
    ).toEqual([
      'claude-fable-5-2',
      'claude-fable-5-1',
      'claude-haiku-5-5',
      'claude-opus-5-6',
      'claude-opus-5-5',
      'claude-opus-5-5-high',
      'claude-sonnet-5-5',
      'claude-sonnet-5-5-high',
    ]);
  });

  test('compares dotted and multi-digit versions numerically', () => {
    expect(
      sort(['gpt-5.10', 'gpt-5.2', 'gpt-6.2', 'gpt-5.2-codex', 'gemini-2.5-pro', 'gemini-3-pro'])
    ).toEqual([
      'gemini-3-pro',
      'gemini-2.5-pro',
      'gpt-6.2',
      'gpt-5.10',
      'gpt-5.2',
      'gpt-5.2-codex',
    ]);
  });

  test('handles glued versions and date suffixes without mixing families', () => {
    expect(
      sort(['qwen2-coder', 'qwen3-coder', 'claude-3-5-sonnet-20241022', 'claude-3-7-sonnet'])
    ).toEqual(['claude-3-7-sonnet', 'claude-3-5-sonnet-20241022', 'qwen3-coder', 'qwen2-coder']);
  });

  test('leaves the input untouched', () => {
    const ids = ['b-1', 'a-1'];
    sort(ids);
    expect(ids).toEqual(['b-1', 'a-1']);
  });
});
