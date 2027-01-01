// The file Studio writes for rekordbox: the name last used, and how to bring it in.

import { element, plural } from "./ui.js";

const NAME = "studio-export-file";

export const lastFile = () => localStorage.getItem(NAME) ?? "rekordbox";

// What was written, and the steps in rekordbox. It reads one file until told of another, so a new name needs one step more.
export function written({ path, tracks, cued, drives, playlists }, asked) {
  const same = asked === lastFile();
  localStorage.setItem(NAME, asked);
  const away = Object.keys(drives).join(" and ");
  const code = element("code", { textContent: path });
  const steps = [
    ...(away ? [[`Plug in ${away}: rekordbox skips files it cannot see.`]] : []),
    [same ? "If rekordbox does not read this file yet, open Preferences, Advanced, Database, and choose it under rekordbox xml: " : "This file has a new name. In rekordbox, open Preferences, Advanced, Database, and choose it under rekordbox xml: ", code],
    ["In the tree on the left, open rekordbox xml and press its refresh arrow. If the entry is missing, turn it on under Preferences, View, Layout."],
    [`Right-click ${playlists.length === 1 ? `“${playlists[0]}”` : "a playlist"} and choose Import Playlist. Try one track first with Import To Collection.`],
  ];
  return [
    element("p", { textContent: `${plural(tracks, "file")} written, ${cued} with cues.` }),
    element("ol", { className: "steps-list" }, steps.map((parts) => element("li", {}, parts))),
  ];
}
