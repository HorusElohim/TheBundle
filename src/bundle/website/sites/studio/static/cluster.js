// The geometry of a cluster: the picked songs in the middle, each with the songs like it around it, the closest nearest.
// A song close to two picked ones stands between them. The same songs always draw the same cluster.

const GOLDEN = Math.PI * (3 - Math.sqrt(5));
const [WIDE, HIGH] = [150, 60]; // the room a song and its name take
const FIRST = 95; // from a picked song to the closest one

// `songs` as the server lists them: `close` holds how close each is to every picked one.
export function layout(picked, songs) {
  const ring = picked.length > 1 ? 150 + 65 * picked.length : 0;
  const hubs = picked.map((song, index) => {
    const angle = (index / picked.length) * 2 * Math.PI - Math.PI / (picked.length === 2 ? 1.33 : 2); // two stand on a diagonal
    return { song, hub: true, r: 17, x: Math.cos(angle) * ring * 1.1, y: Math.sin(angle) * ring };
  });
  const placed = hubs.map(() => 0);
  const order = songs.map((song) => ({ song, at: song.close.indexOf(Math.max(...song.close)) })).sort((a, b) => b.song.close[b.at] - a.song.close[a.at]);
  const nodes = order.map(({ song, at }) => {
    const hub = hubs[at];
    const rank = placed[at];
    placed[at] += 1;
    const [angle, away] = [rank * GOLDEN, FIRST + 34 * Math.sqrt(rank)];
    let [x, y] = [hub.x + Math.cos(angle) * away * 1.35, hub.y + Math.sin(angle) * away];
    song.close.forEach((close, other) => {
      if (other === at || close < 0.4) return;
      const pull = 0.5 * (close / song.close[at]) ** 4;
      x += (hubs[other].x - x) * pull;
      y += (hubs[other].y - y) * pull;
    });
    return { song, at, r: 8, x, y };
  });
  const all = [...hubs, ...nodes];
  for (let round = 0; round < 400 && separate(all); round += 1);
  return all;
}

function separate(all) {
  let touched = false;
  for (let i = 0; i < all.length; i += 1) {
    for (let j = i + 1; j < all.length; j += 1) {
      const [one, other] = [all[i], all[j]];
      const [dx, dy] = [(other.x - one.x || 0.1) / WIDE, (other.y - one.y || 0.1) / HIGH];
      const apart = Math.hypot(dx, dy);
      const room = one.hub || other.hub ? 1.25 : 1;
      if (apart >= room - 0.01) continue;
      const push = (room - apart) / apart;
      const share = one.hub ? 0 : other.hub ? 1 : 0.5; // the picked ones stay where they are
      one.x -= dx * push * WIDE * share; one.y -= dy * push * HIGH * share;
      if (!other.hub) { other.x += dx * push * WIDE * (1 - share); other.y += dy * push * HIGH * (1 - share); }
      touched = true;
    }
  }
  return touched;
}
