// Keep artwork, controls and keyboard focus mounted when only the percentage changes.
export function updateRow(item, data, build, progress) {
  const { share, ...details } = data;
  const signature = JSON.stringify(details);
  if (item?.signature !== signature) {
    const next = build(data);
    next.signature = signature;
    if (item) item.replaceWith(next);
    item = next;
  }
  if (progress && share != null && item.share !== share) {
    item.share = share;
    progress(item, data);
  }
  return item;
}

export function syncRows(list, entries, key, update) {
  const rows = new Map(Array.from(list.children, (node) => [node.dataset.key, node]));
  for (const [index, entry] of entries.entries()) {
    const id = String(key(entry, index));
    const item = update(rows.get(id), entry, index);
    rows.delete(id);
    if (item.dataset.key !== id) item.dataset.key = id;
    if (list.children[index] !== item) list.insertBefore(item, list.children[index] ?? null);
  }
  for (const stale of rows.values()) stale.remove();
}
