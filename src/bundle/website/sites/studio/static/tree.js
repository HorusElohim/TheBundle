// The geometry of the style tree: families fan out from a trunk, styles sit at the tips, and each song is a leaf by its
// strongest style, leaning towards its second. The same library always draws the same tree.

const FAN = (208 * Math.PI) / 180;
const ORDER = ["beyond-electronic", "downtempo", "eurodance", "house", "techno", "trance", "hard-dance", "bass-breaks"]; // left to right
const LIMB = 360; // from the fork to a family
const TWIG = 300; // from a family to its styles
const STAGGER = 95; // every other style stands further out, so neighbours have room
const LEAF = 15; // from one leaf's centre to the next
const LEAN = 0.35;
const GOLDEN = Math.PI * (3 - Math.sqrt(5));
export const TRUNK = 250;

const at = (angle, radius) => ({ x: Math.sin(angle) * radius, y: -Math.cos(angle) * radius });
export const clusterRadius = (count) => (count ? LEAF * 0.62 * Math.sqrt(count) + 6 : 0);

// `styles` as the server lists them, `places` a map from song id to { styles: [[id, share], …] }.
export function layout(styles, places) {
  const leaves = Map.groupBy(Object.entries(places), ([, place]) => place.styles[0][0]);
  const count = (id) => leaves.get(id)?.length ?? 0;
  const families = ORDER.map((id) => styles.find((style) => style.id === id));
  const room = (id) => 0.62 + 0.42 * Math.sqrt(count(id));
  const twigs = families.map((family) => styles.filter((style) => style.parent === family.id));
  const gap = 0.5;
  const total = twigs.flat().reduce((sum, style) => sum + room(style.id), 0) + gap * (families.length - 1);
  const nodes = new Map();
  let walked = 0;
  families.forEach((family, index) => {
    const from = walked;
    twigs[index].forEach((style, place) => {
      const width = room(style.id);
      const angle = ((walked + width / 2) / total - 0.5) * FAN;
      walked += width;
      nodes.set(style.id, { ...style, angle, family: family.id, count: count(style.id), ...at(angle, LIMB + TWIG + (place % 2) * STAGGER) });
    });
    const angle = ((from + walked) / 2 / total - 0.5) * FAN;
    const all = twigs[index].reduce((sum, style) => sum + count(style.id), count(family.id));
    nodes.set(family.id, { ...family, angle, family: family.id, count: count(family.id), all, ...at(angle, LIMB) });
    walked += gap;
  });
  return { nodes, leaves: settle(nodes, leaves) };
}

// Leaves start as a sunflower's seeds around their style, then make room for each other.
function settle(nodes, leaves) {
  const all = [];
  for (const [style, songs] of leaves) {
    const home = nodes.get(style);
    songs.sort(([, a], [, b]) => b.styles[0][1] - a.styles[0][1]); // the purest in the middle
    songs.forEach(([id, place], index) => {
      const radius = LEAF * 0.55 * Math.sqrt(index + 0.5);
      let [x, y] = [home.x + Math.cos(index * GOLDEN) * radius, home.y + Math.sin(index * GOLDEN) * radius];
      const second = place.styles[1] && nodes.get(place.styles[1][0]);
      if (second) {
        const away = Math.hypot(second.x - home.x, second.y - home.y) || 1;
        const pull = Math.min(LEAN * away, clusterRadius(songs.length) + LEAF) * place.styles[1][1];
        x += ((second.x - home.x) / away) * pull;
        y += ((second.y - home.y) / away) * pull;
      }
      all.push({ id, place, style, x, y });
    });
  }
  for (let round = 0; round < 60; round += 1) {
    let moved = false;
    for (let i = 0; i < all.length; i += 1) {
      for (let j = i + 1; j < all.length; j += 1) {
        const [dx, dy] = [all[j].x - all[i].x, all[j].y - all[i].y];
        if (Math.abs(dx) >= LEAF || Math.abs(dy) >= LEAF) continue;
        const apart = Math.hypot(dx, dy) || 0.01;
        if (apart >= LEAF - 0.2) continue;
        const push = (LEAF - apart) / 2 / apart;
        all[i].x -= dx * push; all[i].y -= dy * push;
        all[j].x += dx * push; all[j].y += dy * push;
        moved = true;
      }
    }
    if (!moved) break;
  }
  return all;
}

// A limb leaves the trunk upwards and bends to its family; a twig leaves its family along the limb and bends to its style.
export function path(from, to) {
  const bend = Math.hypot(to.x - from.x, to.y - from.y) * 0.5;
  const start = at(from.angle ?? 0, bend);
  const end = at(to.angle, bend * 0.6);
  return `M${from.x} ${from.y}C${from.x + start.x} ${from.y + start.y} ${to.x - end.x} ${to.y - end.y} ${to.x} ${to.y}`;
}
