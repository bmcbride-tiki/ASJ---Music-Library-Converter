/*
 * apple_music_export.js
 * ---------------------------------------------------------------------------
 * STEP 1 of the pipeline: pull your playlists out of Apple Music.
 *
 * WHERE TO RUN IT
 *   1. Open https://music.apple.com in Chrome or Edge on a computer.
 *   2. Sign in with your Apple ID (top-right "Sign In"). You must be signed in:
 *      the script reads YOUR library, which needs your logged-in session.
 *   3. Click "All Playlists" in the left sidebar and wait for the page to load.
 *   4. Press F12 (or Ctrl+Shift+J) to open Developer Tools, then the "Console" tab.
 *   5. Paste this whole file into the console and press Enter.
 *      (Chrome may ask you to type "allow pasting" first - do that, then paste again.)
 *
 * WHAT IT PRODUCES (saved to your browser's Downloads folder)
 *   library-master.json   - every song from every playlist, duplicates removed.
 *                           This is the to-do list for slsk_fetch.py.
 *   apple-playlists.json  - every playlist with its songs in Apple's order.
 *                           slsk_organize.py uses it to rebuild the playlists in Jellyfin.
 *
 *   If Chrome only saves ONE file, it blocked the second "automatic download".
 *   Click the download icon with a red X at the right end of the address bar,
 *   choose "Always allow music.apple.com to download multiple files", run again.
 *
 * WHY A CONSOLE SCRIPT?
 *   The Apple Music web player shows long playlists as a "virtual" list - only the
 *   rows on screen exist - so copy/paste and "Print to PDF" only capture a few dozen
 *   songs. The page itself, however, carries Apple's MusicKit library object which is
 *   already signed in as you. This script asks MusicKit for the full track lists,
 *   100 at a time, exactly like the page does when you scroll.
 *
 * PRIVACY
 *   Nothing is sent anywhere. The script only reads from Apple (as you) and writes two
 *   files to your own Downloads folder.
 *
 * SETTINGS - edit before pasting if you want
 *   ONLY_PLAYLISTS : [] = all playlists, or e.g. ["Road Trip", "Gym"] for just those
 *   SKIP_PLAYLISTS : playlists to leave out, e.g. ["Sleep Sounds"]
 * ---------------------------------------------------------------------------
 */
(async () => {
  const ONLY_PLAYLISTS = [];          // e.g. ["Road Trip", "Workout"]
  const SKIP_PLAYLISTS = [];          // e.g. ["Sleep Sounds", "Ambient"]

  // --- 1. Wait for MusicKit (the web player's own library client) -------------------
  for (let i = 0; i < 30 && !(window.MusicKit && MusicKit.getInstance()); i++) {
    await new Promise(r => setTimeout(r, 500));
  }
  if (!(window.MusicKit && MusicKit.getInstance())) {
    console.error("MusicKit not found. Are you on music.apple.com and signed in?");
    return;
  }
  const mk = MusicKit.getInstance();

  // --- 2. Name clean-up used for duplicate detection --------------------------------
  // Must stay in step with dedupe_key() in server/slsk_organize.py.
  //   norm()  : lower-case, strip accents, "&" -> "and", punctuation -> spaces
  //   tkey()  : song title without anything in (...) or [...] - "(2016 Remastered)",
  //             "[Bonus Track]" - so different releases of one song count as one
  //   akey()  : first artist only ("A & B", "A, B", "A feat. B" -> "A"), no leading "The"
  const norm = s => (s || "").normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase().replace(/&/g, " and ").replace(/[^a-z0-9]+/g, " ").trim().replace(/\s+/g, " ");
  const tkey = t => norm((t || "").replace(/[\(\[].*?[\)\]]/g, "").trim().replace(/\s'\d\d$/, ""));
  const akey = a => {
    let first = (a || "").split(/,| & | feat\. /i)[0].trim();
    if (first.length <= 2) first = (a || "").split(/ feat\. /i)[0];   // "Up, Bustle & Out"
    return norm(first).replace(/^the /, "");
  };

  // --- 3. List your library playlists (100 per page) --------------------------------
  let playlists = [], off = 0;
  while (true) {
    const r = await mk.api.music("/v1/me/library/playlists", { limit: 100, offset: off });
    playlists.push(...r.data.data);
    if (!r.data.next) break;
    off += 100;
  }
  playlists = playlists.filter(p => {
    const n = (p.attributes.name || "").trim();
    return (!ONLY_PLAYLISTS.length || ONLY_PLAYLISTS.includes(n)) && !SKIP_PLAYLISTS.includes(n);
  });
  console.log(`Found ${playlists.length} playlists - reading tracks...`);

  // --- 4. Read every playlist's tracks, in order -------------------------------------
  const out = [], master = new Map();
  for (const p of playlists) {
    const name = p.attributes.name.trim(), songs = [];
    let o = 0;
    while (true) {
      let r;
      try {
        r = await mk.api.music(`/v1/me/library/playlists/${p.id}/tracks`, { limit: 100, offset: o });
      } catch (e) { break; }                       // empty / smart playlists return an error
      const d = r.data.data || [];
      for (const t of d) {
        const a = t.attributes || {};
        if (!a.name) continue;
        const song = {
          artist: a.artistName || "",
          title: a.name,
          album: a.albumName || "",
          duration: Math.round((a.durationInMillis || 0) / 1000)   // seconds - used to pick the right file
        };
        songs.push(song);
        const k = akey(song.artist) + "|" + tkey(song.title);
        if (!master.has(k)) master.set(k, { ...song, playlist: name });
      }
      if (!r.data.next || !d.length) break;
      o += d.length;
    }
    out.push({ name, description: (p.attributes.description && p.attributes.description.standard) || "", songs });
    console.log(`  ${name}: ${songs.length} songs`);
  }

  // --- 5. Save both files to Downloads ------------------------------------------------
  const save = (obj, filename) => {
    const blob = new Blob([JSON.stringify(obj, null, 1)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = filename;
    document.body.appendChild(a); a.click(); a.remove();
  };
  save([...master.values()], "library-master.json");
  await new Promise(r => setTimeout(r, 1500));
  save(out, "apple-playlists.json");

  const total = out.reduce((s, p) => s + p.songs.length, 0);
  console.log(`Done: ${out.length} playlists, ${total} entries, ${master.size} unique songs.`);
  console.log("Saved library-master.json and apple-playlists.json to your Downloads folder.");
})();
