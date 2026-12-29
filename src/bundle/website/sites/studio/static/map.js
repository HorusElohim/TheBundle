// The geometry of the radio's map: artists played together pull each other close, all others push apart. A circle holds one
// dot for each song. The same library always draws the same map.

const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const DOT = 15; // from one song's centre to the next
const ROUNDS = 420;
const STEP = 60;
const SPACE = 40; // how much room an artist takes
const GAP = 15; // between circles
const LOOSE = 1.9; // how much larger the disc is than its circles
const WIDE = 1.12; // a little wider than high, as screens are
const HOME = 0.05; // towards the middle, so that small groups do not drift away

export const radiusOf = (songs) => (songs ? DOT * 0.62 * Math.sqrt(songs) + 9 : 9);

// Where the songs of a circle sit, around its centre: the seeds of a sunflower.
export const dots = (count) => Array.from({ length: count }, (_, index) => {
  const radius = count > 1 ? DOT * 0.58 * Math.sqrt(index + 0.35) : 0;
  return { x: Math.cos(index * GOLDEN) * radius, y: Math.sin(index * GOLDEN) * radius };
});

// `artists` as the server lists them, `links` as [index, index, closeness]. First everybody finds their company, free to
// pass through each other; then the circles make room.
export function layout(artists, links) {
  const nodes = artists.map((artist, index) => {
    const spread = 30 * Math.sqrt(index + 1);
    return { ...artist, r: radiusOf(artist.songs.length), ties: 0, x: Math.cos(index * GOLDEN) * spread, y: Math.sin(index * GOLDEN) * spread };
  });
  for (const [a, b] of links) { nodes[a].ties += 1; nodes[b].ties += 1; }
  const together = nodes.filter((node) => node.ties);
  const wires = links.map(([a, b, close]) => ({ a: nodes[a], b: nodes[b], pull: (0.25 + close) / Math.sqrt(Math.min(nodes[a].ties, nodes[b].ties)) }));
  for (let round = 0; round < ROUNDS; round += 1) gather(together, wires, STEP * (1 - round / ROUNDS) ** 1.5 + 1);
  fill(together);
  shelve(nodes.filter((node) => !node.ties), together);
  // Neighbours share a colour: the hue is the direction from the middle, paler towards it.
  const far = Math.max(...together.map((node) => Math.hypot(node.x, node.y)), 1);
  for (const node of nodes) node.color = node.alone ? "#a6ada0" : `hsl(${Math.round((Math.atan2(node.y, node.x) * 180) / Math.PI + 360) % 360} ${Math.round(45 + 45 * Math.min(1, (1.4 * Math.hypot(node.x, node.y)) / far))}% 66%)`;
  return nodes;
}

// One step of everybody pushing each other away and links pulling, no further than `step`.
function gather(nodes, wires, step) {
  for (const node of nodes) { node.dx = -node.x * HOME; node.dy = -node.y * HOME; }
  for (let i = 0; i < nodes.length; i += 1) {
    for (let j = i + 1; j < nodes.length; j += 1) {
      const [dx, dy] = [nodes[j].x - nodes[i].x || 0.1, nodes[j].y - nodes[i].y || 0.1];
      const push = (SPACE * SPACE) / (dx * dx + dy * dy);
      nodes[i].dx -= dx * push; nodes[i].dy -= dy * push;
      nodes[j].dx += dx * push; nodes[j].dy += dy * push;
    }
  }
  for (const { a, b, pull } of wires) {
    const [dx, dy] = [b.x - a.x, b.y - a.y];
    const strength = (Math.hypot(dx, dy) / SPACE) * pull;
    a.dx += dx * strength; a.dy += dy * strength;
    b.dx -= dx * strength; b.dy -= dy * strength;
  }
  for (const node of nodes) {
    const far = Math.hypot(node.dx, node.dy) || 1;
    node.x += (node.dx / far) * Math.min(far, step);
    node.y += (node.dy / far) * Math.min(far, step);
  }
}

// Spread everybody evenly over a disc, in their direction and in their order from the middle: no empty space, no outliers.
function fill(nodes) {
  const inside = [...nodes].sort((a, b) => Math.hypot(a.x, a.y) - Math.hypot(b.x, b.y));
  let covered = 0;
  for (const node of inside) {
    covered += (node.r + GAP) ** 2;
    const [from, to] = [Math.hypot(node.x, node.y) || 1, Math.sqrt(covered * LOOSE)];
    node.x *= (to / from) * WIDE; node.y *= to / from;
  }
  for (let round = 0; round < 300 && separate(nodes); round += 1);
}

// Push overlapping circles apart; true while some still touched.
function separate(nodes) {
  let touched = false;
  for (let i = 0; i < nodes.length; i += 1) {
    for (let j = i + 1; j < nodes.length; j += 1) {
      const [one, other] = [nodes[i], nodes[j]];
      const [dx, dy] = [other.x - one.x || 0.1, other.y - one.y || 0.1];
      const room = one.r + other.r + GAP;
      const apart = Math.hypot(dx, dy);
      if (apart >= room - 0.5) continue;
      const push = (room - apart) / 2 / apart;
      one.x -= dx * push; one.y -= dy * push;
      other.x += dx * push; other.y += dy * push;
      touched = true;
    }
  }
  return touched;
}

// Artists nobody connects to the others stand in rows below the map, instead of pretending to belong somewhere.
function shelve(strangers, others) {
  const box = others.length ? boxOf(others, 0) : { x: -300, y: 0, width: 600, height: 0 };
  const step = 74;
  const across = Math.max(1, Math.floor(box.width / step));
  strangers.forEach((node, index) => {
    const row = Math.floor(index / across);
    const inRow = Math.min(across, strangers.length - row * across);
    node.x = box.x + box.width / 2 + ((index % across) - (inRow - 1) / 2) * step;
    node.y = box.y + box.height + 90 + row * 78;
    node.alone = true;
  });
}

export function boxOf(nodes, room, side = room) {
  const [left, right] = [Math.min(...nodes.map((node) => node.x - node.r)), Math.max(...nodes.map((node) => node.x + node.r))];
  const [top, bottom] = [Math.min(...nodes.map((node) => node.y - node.r)), Math.max(...nodes.map((node) => node.y + node.r))];
  return { x: left - side, y: top - room, width: right - left + 2 * side, height: bottom - top + 2 * room };
}
