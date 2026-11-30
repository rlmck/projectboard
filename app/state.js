// ProjectBoard - this file was split out of the former single app.js. The pieces load as
// ordered classic <script>s sharing ONE global scope (no ES modules, no build step). Order:
// state, core, problems, admin, account, authoring, circuits, challenge, leaderboard, wall, trace, setup, holdedit, app. This file: Supabase client + channel, grade ladders, and all shared mutable state.

  // ── This page's version ──────────────────────────────────────────────────────
  // build.sh stamps ?v=<CACHE> onto every script and stylesheet URL of the deployed
  // pages (local preview has none), and sw.js answers each versioned URL with that
  // version's file only, so one load never mixes two versions. The bundled data and
  // the fallback photo are fetched with the same stamp (assetUrl), for the same reason.
  const ASSET_V = (() => {
    const m = document.currentScript && /[?&]v=([\w-]+)/.exec(document.currentScript.src);
    return m ? `?v=${m[1]}` : '';
  })();
  const PAGE_VERSION = ASSET_V ? ASSET_V.slice(3) : 'pb-local';   // = sw.js's CACHE for this version
  const assetUrl = name => name + ASSET_V;

  // ── Supabase client ──────────────────────────────────────────────────────────
  const { createClient } = supabase;
  const SUPA_URL = 'https://uqirowyfqwiceyjznosl.supabase.co';
  const sb = createClient(
    SUPA_URL,
    'eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJpc3MiOiJzdXBhYmFzZSIsInJlZiI6InVxaXJvd3lmcXdpY2V5anpub3NsIiwicm9sZSI6ImFub24iLCJpYXQiOjE3NzkyODMwMzAsImV4cCI6MjA5NDg1OTAzMH0.gOxEeiW9Ej1ol_w2qyAT2wvPGf8N8ECAwuJ4lO6GDpA'
  );

  // ── Realtime channel for casting (unchanged contract: board:HangoutPortland) ──
  // Never subscribed: the app only sends, so it holds no WebSocket. A cast goes
  // out with channel.httpSend(), one REST POST that resolves once the Realtime
  // server has accepted the broadcast (202) and rejects otherwise, so a dead
  // connection can't report a false success. Subscribers (the Pi) receive the
  // same event and payload as they did from the old socket send. If a feature
  // ever needs to RECEIVE (Phase 2 status from the Pi), subscribe on that view only.
  const channel = sb.channel('board:HangoutPortland');

  // ── Wall-screen mode ─────────────────────────────────────────────────────────
  // The kiosk next to the board opens /?wall (pi/systemd/kiosk.service). It shows
  // the wall layout (wall.js) instead of the phone views. The flag lives in the
  // URL, so a reload or an update keeps it; nothing else about the app changes.
  const WALL = new URLSearchParams(location.search).has('wall');
  // The wall key (db/35): kiosk.service opens /?wall#k=<key> with the key the Pi
  // made (/etc/projectboard/wall-key). It's kept on the device and sent only with
  // a problem made on the wall (wall_create_problem). A #fragment never leaves the
  // browser, and it's taken off the address straight away (before the router or
  // the history stamps run, so there's no stamp to keep yet).
  let WALL_KEY = '';
  if (WALL) {
    const m = /^#k=([A-Za-z0-9_-]*)$/.exec(location.hash);
    try {
      if (m && m[1]) localStorage.setItem('pb-wall-key', m[1]);
      WALL_KEY = localStorage.getItem('pb-wall-key') || '';
    } catch (e) {
      WALL_KEY = m ? m[1] : '';
    }
    if (m) history.replaceState(history.state, '', location.pathname + location.search);
  }

  // ── Grade ordering (boulder problems) ────────────────────────────────────────
  // Stored / matched lowercase (these strings are the DB values); displayed as
  // capitalised Font grades (6a -> 6A) via fontGrade(). Circuits use a separate
  // lowercase French sport ladder (SPORT_GRADE_ORDER) and are NOT capitalised.
  // The low end is collapsed into two buckets: everything up to and including the
  // old 5b+ is "5", and the old 5c/5c+ are "5+"; 6a and up are unchanged. The DB
  // values were remapped to match (db/19_regrade_boulders.sql).
  const GRADE_ORDER = ['5','5+','6a','6a+','6b','6b+','6c','6c+','7a','7a+','7b','7b+','7c','7c+','8a'];
  // Unknown grades (e.g. "Project") sort to the end. Case-insensitive for safety.
  const gradeRank = g => { const i = GRADE_ORDER.indexOf(String(g || '').toLowerCase()); return i === -1 ? 999 : i; };
  // Display a boulder grade as capitalised Font (display-only; the value stays lowercase).
  const fontGrade = g => String(g || '').toUpperCase();

  // ── State ────────────────────────────────────────────────────────────────────
  let allProblems = [];
  let searchQuery = '';
  let loaded = false;
  let currentView = 'list';
  let listScroll = 0;
  let circuitsScroll = 0; // the circuit list's scroll position, kept across a visit to a circuit
  let currentProblem = null;
  let detailTrail = [];  // problem ids swiped through to reach the current one,
                         // oldest first — deleting steps back along it.
  let shuffleOn = false;  // detail view: swiping forward jumps to a random problem
  let shuffleBack = [];   // shuffle path behind the current problem (ids, oldest first)
  let shuffleFwd = [];    // …and ahead of it, after swiping back (next one last)
  let HOLD_MAP = null;   // hold id -> {x,y} %, from board_config or bundled hold_map.json
  let HOLD_SHAPES = null; // hold id -> [[x,y],…] % polygon, from board_config (admin) or bundled hold_shapes.json (problem + circuit overlays, and the #outlines editor)
  let MIRROR_MAP = null; // hold id -> mirror-partner hold id (bundled mirror_map.json); self = centre/no-partner
  let HOLD_INFO = null;  // hold id -> {name, kind, mirror}, from the holds table (db/41): kind hand | foot | feet_sign
  let FOOT_HOLDS = null; // foothold id -> {x, y, pts}, from the holds table (db/42): Specific feet's positions and outlines (footholds aren't in board_config's copies)
  let holdsHaveMirror = false;          // true once the holds table supplied the mirror partners (board_config's then step aside)
  let feetLive = false;                 // true once FOOT_HOLDS came from the holds table this session (the live board)
  let footVersion = null;               // the board version FOOT_HOLDS belong to (live read, saved copy or foot_holds.json's __meta): feetUsable() (BRD-07)
  let detailMirror = false; // detail view is showing the left/right-mirrored problem
  let BOARD_IMG = assetUrl('board-fallback.jpg'); // resolved board image URL (Supabase upload, else the bundled fallback: a snapshot of the live photo)
  let configHasMap = false;             // true once board_config supplied a hold map (suppresses the bundled fallback)
  let configHasMirror = false;          // true once board_config supplied a mirror map (suppresses the bundled fallback)
  let configHasShapes = false;          // true once board_config supplied hold outlines (suppresses the bundled fallback)
  let boardConfigVersion = null;        // board_config.updated_at — the board the live map/image belong to
  let bundledMapVersion = null;         // hold_map.json's __meta.board_updated_at — the live board it's a snapshot of (tools/snapshot_board.py)
  let boardAspect = 0;                  // board image naturalWidth/naturalHeight (0 = not measured yet)
  const BOARD_BUCKET = 'board';         // Supabase Storage bucket holding the uploaded board image
  let session = null;    // Supabase auth session (null = guest)
  let authReady = false; // true once the session AND (if signed in) the profile are known — route guards wait for it
  let profile = null;    // { id, username, is_admin, is_super_admin, is_public } for the signed-in user
  let profileNames = {}; // account id -> current username (for live setter names)
  let myTicks = new Set();         // problem_ids ticked in ANY orientation (the ✓ flag + "Total ticks")
  let myTicksNormal = new Set();   // problem_ids sent in the normal orientation
  let myTicksMirrored = new Set(); // problem_ids sent in the mirrored orientation
  let myFaves = new Set();        // problem_ids the signed-in user has favourited (likes)
  let myCircuitFaves = new Set(); // circuit ids the signed-in user has favourited
  let favesOnly = false;          // list filter: show only favourited problems
  let benchOnly = false;          // list filter: show only benchmark problems
  let excludeDone = false;        // list filter: hide fully-done (both orientations sent)
  // The problem list's default order: New on phones, Most cast on the wall kiosk (db/50),
  // whose users are mostly guests: what people actually put on the board.
  const DEFAULT_LIST_SORT = WALL ? 'cast' : 'new';
  let listSort = DEFAULT_LIST_SORT; // problem list order: 'new' | 'random' | 'easy' | 'hard' | 'popular' | 'cast' (LIST_SORTS, problems.js)
  let listRandom = new Map();     // Random's order: problem id -> a random key, drawn when Random is chosen
  let tickCounts = new Map();     // Popular's order: problem id -> distinct climbers who ticked it (db/38)
  let tickCountsAt = 0;           // when tickCounts was fetched (ms; 0 = never)
  let castCounts = new Map();     // Most cast's order: problem id -> casts on the board, every source (db/50)
  let castCountsAt = 0;           // when castCounts was fetched (ms; 0 = never)
  let gradeLo = null;             // grade range filter: the lowest grade shown (null = no lower limit)
  let gradeHi = null;             // ...and the highest (null = no upper limit); either set hides unknown grades
  let circuitFavesOnly = false;   // circuit list filter: only favourited circuits
  let circuitLoopOnly = false;    // circuit list filter: only looping circuits
  let circuitSort = 'new';        // circuit list order: 'new' (default) | 'random' | 'easy' | 'hard' (CIRCUIT_SORTS, circuits.js)
  let circuitRandom = new Map();  // Random's order for circuits: circuit id -> a random key
  let circuitGradeLo = null;      // the circuit grade range (sport ladder), as gradeLo / gradeHi
  let circuitGradeHi = null;
  let filterKind = null;          // the open Filter sheet (phone) or panel (wall): 'problems' | 'circuits' | null
  let holdPicks = [];             // the hold filter (problems): hold ids in the order tapped; a problem must use them all, as set
  let circuitHoldPicks = [];      // ...and the circuits' (any hold in hold_sequence)
  let holdPickerOpen = false;     // phone: the hold picker screen (#hp-screen) is open over the Filter sheet
  let holdsDirty = false;         // picks changed since the list last rendered: it catches up when the picker or panel closes
  let authMode = 'signup'; // the #auth mode: 'signup' (create an account: nickname + PIN twice) | 'signin'

  // ── Create-a-problem state ───────────────────────────────────────────────────
  let createRoles = {};        // hold id -> 'start' | 'int' | 'finish'
  let createGrade = '';        // selected grade
  let createFeet = 'any';      // the feet rule: 'any' | 'orange' | 'black' | 'specific' (FEET_RULES in core.js)
  let createFeetHolds = [];    // Specific feet: the footholds picked, in the order tapped (1–30; createFeet is 'specific' exactly while it's not empty)
  let editingProblemId = null; // when set, the create view is editing this problem (#create/<id>: an admin, or its owner) instead of creating
  let createEditBase = '';     // the edit's starting point (problemEditKey()), to tell whether anything changed
  let createUndo = [];         // earlier snapshots { roles, feet, feetHolds }, newest last (the create view's Undo)

  // ── Circuits ──────────────────────────────────────────────────────────────────
  // Sport grades (lowercase French), a different ladder from boulder problems.
  const SPORT_GRADE_ORDER = ['4','5a','5b','5c','6a','6a+','6b','6b+','6c','6c+','7a','7a+','7b','7b+','7c','7c+','8a','8a+','8b'];
  const sportRank = g => { const i = SPORT_GRADE_ORDER.indexOf(g); return i === -1 ? 999 : i; };
  // Move to Circuits (admins, db/40): a problem's Font grade -> a best-guess sport
  // grade for the pre-filled circuit, one step up the sport ladder (the admin checks
  // it; the Font grade is shown beside it). The one place this table lives. A grade
  // not in it (e.g. "Project") pre-fills nothing.
  const FONT_TO_SPORT = {
    '5': '5c', '5+': '6a', '6a': '6a+', '6a+': '6b', '6b': '6b+', '6b+': '6c',
    '6c': '6c+', '6c+': '7a', '7a': '7a+', '7a+': '7b', '7b': '7b+', '7b+': '7c',
    '7c': '7c+', '7c+': '8a', '8a': '8a+'
  };

  let allCircuits = [];
  let circuitsLoaded = false;
  let circuitsError = null;          // last load error (the list shows "Failed to load circuits")
  let circuitSearch = '';
  let currentCircuit = null;
  let circuitTrail = [];  // circuit ids swiped through to reach the current one (as detailTrail)

  // Create-a-circuit state. The route is one ORDERED sequence (dups allowed);
  // start = the first ccStartCount holds, finish = the last hold.
  let ccSeq = [];          // ordered hold ids
  let ccStartCount = 2;    // 1 or 2
  let ccLoop = false;
  let ccGrade = '';
  let ccEditingId = null;  // when set, the circuit create view is editing this circuit (#circuit-create/<id>)
  let ccEditBase = '';     // the edit's starting point (circuitEditKey())
  let ccMoveId = null;     // when set, the screen is moving this PROBLEM into Circuits (#move/<problem id>, admins)

  // ── Leaderboard ─────────────────────────────────────────────────────────────
  let leaderboard = [];          // [{ rank, user_id, username, points, sends }] from the leaderboard() RPC
  let leaderboardLoaded = false;
  let leaderboardError = null;   // last load error (Ranks shows "Couldn’t load the leaderboard")
  let ranksTab = 'points';       // which board Ranks shows: 'points', or a challenge id

  // ── Challenges (db/31; challenge.js) ─────────────────────────────────────────
  let allChallenges = [];        // active challenges: { id, circuit_id, name, protocol }
  let challengesLoaded = false;
  let challengeBoards = {};      // challenge id -> { rows, loaded, error } from challenge_leaderboard()
  let challengeMine = {};        // challenge id -> { rows, loaded, error }: the signed-in user's own attempts
  let challengeRun = null;       // the attempt in progress (also kept on the device, see challenge.js)
  let compareSel = [];           // Ranks: user ids picked to compare (up to 3)

  const isTicked = id => myTicks.has(String(id));
  // "Fully done" = sent in BOTH the normal and mirrored orientation (the Exclude Done filter).
  const isFullyDone = id => myTicksNormal.has(String(id)) && myTicksMirrored.has(String(id));
  const isFaved = id => myFaves.has(String(id));
  const isCircuitFaved = id => myCircuitFaves.has(String(id));

  // Outline heart (CSS fills it red via .faved). Reused on cards + detail headers.
  const HEART_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.84 4.61a5.5 5.5 0 0 0-7.78 0L12 5.67l-1.06-1.06a5.5 5.5 0 0 0-7.78 7.78l1.06 1.06L12 21.23l7.78-7.78 1.06-1.06a5.5 5.5 0 0 0 0-7.78z"></path></svg>';

