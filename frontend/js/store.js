// Data shared by gallery, playlist and player. No DOM dependencies.
export const state = {
  root: null,
  view: 'all',
  smart: null,
  editingSmart: false,
  folder: '',
  tree: [],
  tags: [],
  selected: new Set(),
  batch: new Set(),
  query: new URLSearchParams(),
  nextCursor: null,
  videos: new Map(),
  visibleIds: [],
  queue: [],
};

export function indexVideos(items, append = false) {
  if (!append) {
    state.videos.clear();
    state.visibleIds = [];
  }
  for (const v of items) {
    if (!state.videos.has(v.id)) state.visibleIds.push(v.id);
    state.videos.set(v.id, v);
  }
}

export function onlineSnapshot() {
  return state.visibleIds.filter(id => state.videos.get(id)?.is_available);
}

export function startQueue(ids) {
  state.queue = [...ids];
  return state.queue;
}

// A changed membership or sort key requires a new ordered page, even for one edit.
export function canPatch(changes) {
  const p = state.query;
  if (state.view === 'playlist' || state.smart) return false;
  if ('is_favorite' in changes && p.get('favorite_only') === 'true') return false;
  if ('rating' in changes && (p.get('sort') === 'rating' || p.has('rating') || p.has('min_rating'))) return false;
  const tags = Object.keys(changes).some(k => k.includes('tag'));
  if (tags && (p.has('tags') || p.has('exclude_tags'))) return false;
  return !((tags || 'notes' in changes) && p.get('q')?.trim());
}
