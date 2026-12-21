/**
 * Display order for model lists: by family (claude-opus, gemini, gpt...), newest version
 * first, the base model before its variants (claude-opus-5-5 before claude-opus-5-5-high).
 * The backend returns models in registry order, which reads as random; this makes the newest
 * model of each family the first one, so a missing release is visible at a glance.
 */

interface ModelKey {
  family: string;
  version: number[];
  variant: string;
}

const DATE = /^\d{8}$/;

function modelKey(id: string): ModelKey {
  const family: string[] = [];
  const version: number[] = [];
  const variant: string[] = [];
  for (const token of id
    .toLowerCase()
    .split(/[-_.\s/]+/)
    .filter(Boolean)) {
    if (variant.length) {
      variant.push(token);
      continue;
    }
    const number = /^(\d+)([a-z]*)$/.exec(token);
    if (number && !DATE.test(token)) {
      version.push(Number(number[1]));
      if (number[2]) variant.push(number[2]);
      continue;
    }
    // A version glued to the family name, such as qwen3 or o3.
    const glued = version.length ? null : /^([a-z]+)(\d+)$/.exec(token);
    if (glued) {
      family.push(glued[1]);
      version.push(Number(glued[2]));
      continue;
    }
    if (version.length) variant.push(token);
    else family.push(token);
  }
  return { family: family.join('-'), version, variant: variant.join('-') };
}

export function compareModelIds(a: string, b: string): number {
  const left = modelKey(a);
  const right = modelKey(b);
  if (left.family !== right.family) return left.family < right.family ? -1 : 1;
  const length = Math.max(left.version.length, right.version.length);
  for (let index = 0; index < length; index += 1) {
    const diff = (right.version[index] ?? -1) - (left.version[index] ?? -1);
    if (diff) return diff;
  }
  if (left.variant !== right.variant) {
    if (!left.variant) return -1;
    if (!right.variant) return 1;
    return left.variant < right.variant ? -1 : 1;
  }
  return a < b ? -1 : a > b ? 1 : 0;
}

/** A sorted copy; the input is left untouched. */
export function sortModelsBy<T>(items: readonly T[], id: (item: T) => string): T[] {
  return [...items].sort((a, b) => compareModelIds(id(a), id(b)));
}
