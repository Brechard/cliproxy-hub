/**
 * Display order for model lists: grouped by model type (claude-opus, claude-sonnet, gpt-image…),
 * newest version first, the base model before its variants (claude-opus-5-5 before
 * claude-opus-5-5-high). The backend returns models in registry order, which reads as random;
 * this puts the newest model of each type first, so a missing release is visible at a glance.
 */

interface ModelKey {
  family: string;
  version: number[];
  variant: string;
}

const DATE = /^\d{8}$/;

/**
 * Family is the name before the version (claude-opus-5-5 → claude-opus). When only the vendor
 * precedes it, the first word after joins it, so claude-3-7-sonnet groups with claude-sonnet-5
 * and gemini-2.5-pro with gemini-3-pro. A routing prefix (Team/claude-opus-5-5) stays in front
 * of the family, so prefixed models form their own groups: team/claude-opus.
 */
function modelKey(id: string): ModelKey {
  const slash = id.lastIndexOf('/');
  const prefix = slash >= 0 ? `${id.slice(0, slash).toLowerCase()}/` : '';
  const name = id.slice(slash + 1);
  const before: string[] = [];
  const version: number[] = [];
  const after: string[] = [];
  let versionDone = false;
  for (const token of name
    .toLowerCase()
    .split(/[-_.\s]+/)
    .filter(Boolean)) {
    const number = /^(\d+)([a-z]*)$/.exec(token);
    if (!versionDone && number && !DATE.test(token)) {
      version.push(Number(number[1]));
      if (number[2]) {
        after.push(number[2]);
        versionDone = true;
      }
      continue;
    }
    // A version glued to the name, such as qwen3 or o3.
    const glued = version.length ? null : /^([a-z]+)(\d+)$/.exec(token);
    if (glued) {
      before.push(glued[1]);
      version.push(Number(glued[2]));
      continue;
    }
    if (version.length) {
      versionDone = true;
      after.push(token);
    } else {
      before.push(token);
    }
  }
  if (version.length && before.length === 1 && after.length && !DATE.test(after[0])) {
    before.push(after.shift() as string);
  }
  return { family: prefix + before.join('-'), version, variant: after.join('-') };
}

export const modelFamily = (id: string): string => modelKey(id).family;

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
    // Dated snapshots: the newest date first.
    if (DATE.test(left.variant) && DATE.test(right.variant)) {
      return left.variant > right.variant ? -1 : 1;
    }
    return left.variant < right.variant ? -1 : 1;
  }
  return a < b ? -1 : a > b ? 1 : 0;
}

/** A sorted copy; the input is left untouched. */
export function sortModelsBy<T>(items: readonly T[], id: (item: T) => string): T[] {
  return [...items].sort((a, b) => compareModelIds(id(a), id(b)));
}

export interface ModelFamilyGroup<T> {
  /** Stable key, such as claude-opus. */
  family: string;
  /** Heading without the vendor when it adds nothing: claude-opus → Opus, gpt-image → Image. */
  label: string;
  /** Newest first; items[0] is the latest of the family. */
  items: T[];
}

const CASING: Record<string, string> = { gpt: 'GPT', glm: 'GLM', oss: 'OSS', vl: 'VL' };
const displayWord = (word: string) =>
  CASING[word] ?? (word ? word[0].toUpperCase() + word.slice(1) : word);

const splitFamily = (family: string) => {
  const slash = family.lastIndexOf('/');
  return { prefix: family.slice(0, slash + 1), name: family.slice(slash + 1) };
};

/** Drops a leading vendor word that several families share: claude-opus → Opus. */
function familyLabel(family: string, sharedVendors: ReadonlySet<string>, sample: string): string {
  const { name } = splitFamily(family);
  // The prefix as written in the model id, not the lower-cased key: Team, not team.
  const prefix = sample.slice(0, sample.lastIndexOf('/') + 1);
  const words = name.split('-').filter(Boolean);
  if (words.length > 1 && sharedVendors.has(words[0])) words.shift();
  const label = words.map(displayWord).join(' ') || name;
  return prefix ? `${prefix.slice(0, -1)} · ${label}` : label;
}

/** Families in alphabetical order, each sorted newest first. */
export function groupModelsByFamily<T>(
  items: readonly T[],
  id: (item: T) => string
): ModelFamilyGroup<T>[] {
  const groups = new Map<string, T[]>();
  for (const item of sortModelsBy(items, id)) {
    const family = modelFamily(id(item)) || id(item).toLowerCase();
    const list = groups.get(family);
    if (list) list.push(item);
    else groups.set(family, [item]);
  }
  const vendorCounts = new Map<string, number>();
  for (const family of groups.keys()) {
    const vendor = splitFamily(family).name.split('-')[0];
    vendorCounts.set(vendor, (vendorCounts.get(vendor) ?? 0) + 1);
  }
  const sharedVendors = new Set(
    [...vendorCounts].filter(([, count]) => count > 1).map(([vendor]) => vendor)
  );
  return [...groups.entries()].map(([family, list]) => ({
    family,
    label: familyLabel(family, sharedVendors, id(list[0])),
    items: list,
  }));
}
