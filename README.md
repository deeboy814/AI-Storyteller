# AI Storyteller

A private, browser-based game where an AI plays the narrator. You write (or import) a **story prompt**: the world, the characters, the rules and the writing style. Each turn you type what your character does, and the AI narrates what happens next, remembering the story as it grows. It can also keep a **cast** with portraits and outfits, track stats in a **side panel**, draw pictures, turn pictures into short **videos**, and read the story aloud.

Everything runs on your own computer. Your stories, pictures and settings are stored in the `data` folder next to the app. The only things that leave your computer are the text sent to the AI service you choose (Claude, ChatGPT, Gemini or Grok) and, for pictures drawn online, the picture prompts and reference pictures sent to that picture service. Local models (Ollama, ComfyUI) send nothing anywhere.

What changed in each version is listed in [CHANGELOG.md](CHANGELOG.md).

**Contents:** [What it is and isn't](#what-this-app-is-and-what-it-is-not) · [Download and install](#download-and-install) · [What you need](#what-you-need) · [Starting and stopping](#starting-and-stopping) · [Before your first story: settings to check](#before-your-first-story-settings-to-check) · [Welcome guide and moving computers](#the-welcome-guide) · [Quick start](#quick-start-five-minutes) · [Using the app](#using-the-app) ([playing](#playing), [story settings](#story-settings), [cast and pictures](#cast-pictures-and-the-player), [outfits and places](#a-characters-pictures-outfits-places-and-the-picture-bin), [videos](#videos-moving-pictures)) · [Settings reference](#settings-reference) · [Troubleshooting](#troubleshooting) · [Technical notes](#technical-notes)

---

## What this app is, and what it is not

**It is** a program you run on your own computer. It gives you the play screen, memory, side panel, cast and picture tools, and connects to an AI that you choose to write the story. You open it in your web browser, but nothing is hosted online: stories, pictures and settings stay in the `data` folder next to the app.

**It does not:**
- **Include an AI.** The writing comes from an AI you connect yourself (an online service with its own account and billing, or a free local one you install). Without one, the app cannot write anything.
- **Include stories, characters or pictures of its own.** It ships with two small example prompts and one example story package (*The Lantern Market*, in `examples/`), which shows the app's main story features. You write, paste or import your own story prompt.
- **Cost anything itself.** The app is free. Online AIs and online picture services charge you directly, per use.
- **Decide what content is allowed.** Your chosen AI service has its own rules and may refuse or filter some content. The app's adult setting only lets the narrator try; it can't override a provider's rules. Content involving anyone under 18 is never written.
- **Work as a multiplayer or online game.** It is for one player. You can open it from your phone or tablet on your home network, but it is not a website for others.
- **Run on macOS or phones.** It runs on **Linux (Ubuntu, well tested)** and **Windows 10/11 (tested on a real Windows computer)**. The computer has to stay on while you play.
- **Guarantee quality.** Story quality, how well rules and stats are followed, and picture quality depend on the AI and picture model you pick. Small local models are noticeably weaker than the big online ones.
- **Make whole-app backups by itself** unless you turn that on (Settings → Backup & updates). It does keep automatic copies of each story's text and settings (not of its pictures).

**Before you can properly start, you need:**

| You need | Required? | Notes |
|---|---|---|
| A **Linux (Ubuntu) or Windows 10/11** computer with **Python 3.10+** and a web browser | Yes | The installer checks Python for you. On Windows, install Python from python.org first and tick *Add python.exe to PATH*. |
| **One AI to narrate**: an online AI (account, payment method, API key) **or** a local AI through Ollama | Yes | Online: a few cents per turn, billed separately from any chat subscription. Local: free, but needs a capable graphics card (about 12 GB of video memory for a good one). |
| **A story prompt** | Yes | Paste the example in `examples/`, or write or import your own. |
| A spending limit set in Settings | Strongly advised | Prevents a surprise bill with online AIs. |
| **A picture maker** (online service, or ComfyUI on your own graphics card) | No | Only for drawn portraits and scene pictures. Stories play fine without it. |
| Portraits, trackers, quests, voices | No | Optional extras, all off or empty until you set them up. |

---

## Download and install

1. **Download:** on the project's GitHub page open **Releases**, download the newest `.zip` (or `.tar.gz`) and unzip it. (Or run `git clone https://github.com/deeboy814/AI-Storyteller.git`.)
   **On Windows, do this instead of steps 2 and 3:** open the folder and double-click **`install.bat`** (needs [Python 3.10+](https://www.python.org/downloads/) installed with *Add python.exe to PATH* ticked). It installs the libraries into the folder (nothing system-wide) and puts an **AI Storyteller** shortcut on your Desktop and Start menu. Then double-click that shortcut (or `launch.bat`). If Windows SmartScreen warns about the scripts, choose *More info → Run anyway*. The rest of this README works the same on Windows; where it shows `./something.sh`, use the matching `.bat` file instead.
2. **Linux: open a terminal in the unzipped folder** (right-click inside it → *Open in Terminal*) and run:

   ```bash
   ./install.sh
   ```

   It checks Python, installs the app's libraries into the folder (nothing system-wide), adds an **AI Storyteller** icon to your Desktop and application menu, and offers to install Ollama (free local models). Answer the questions, or run `./install.sh --yes` to accept the optional steps. It is safe to run again.
3. **Start the app:** double-click **AI Storyteller** (or run `./launch.sh`). Your browser opens the app at `http://127.0.0.1:8000`. Everything stays on your computer.
4. The **welcome guide** opens. Pick how you want to begin (restore a backup, try the example story, paste a story prompt, open a story package, or continue a story played elsewhere) and it suggests a narrator and, if you want pictures, a picture maker that suit that story and this computer. See [The welcome guide](#the-welcome-guide). The settings in [Before your first story](#before-your-first-story-settings-to-check) are worth a look afterwards.

It runs on Linux (tested on Ubuntu) and Windows 10/11 (tested on a real Windows computer; if something fails, see Troubleshooting and please report it). It needs **Python 3.10 or newer**. To remove the desktop icon later run `./uninstall.sh` (Windows: `uninstall.bat`); your stories are not touched.

Want to see a finished story package? Import `examples/Example Story Package - The Lantern Market.zip` with **📦 Open a story package**: a complete, playable tour of the app's story features (prompt, openings, cast with pictures, outfits, character sheets and generic characters, species, places, a short video, trackers, dice, timed story beats, lore, a world clock, items, command buttons, endings and a starter character) whose prompt carries `GUIDE:` notes saying where each feature is and how to try it; `examples/lantern-market/HOW-TO-BUILD-A-STORY-PACKAGE.md` walks through building your own. Or paste `examples/the-lighthouse-keepers.md` (a small original story prompt) into **New story**; `examples/story-prompt-template.md` explains how to write your own.

## What you need

- A computer running **Ubuntu Linux** or **Windows 10/11** (both are covered below).
- **At least one AI to narrate**, either:
  - an **online AI** (Claude, ChatGPT, Gemini or Grok): you create an account with the company, add a payment method and get an *API key* (a long password for apps). Online AIs are the easiest and write the best stories, but they cost money per use (typically a few cents per turn). They bill separately from any chat subscription you may have. Where to get a key:
    - Claude: console.anthropic.com → API Keys
    - ChatGPT (OpenAI): platform.openai.com → API keys
    - Gemini (Google): aistudio.google.com → Get API key
    - Grok (xAI): console.x.ai → API keys
    - **Tested and working:** Claude, ChatGPT, Gemini and Grok have each been tried in the app for story writing, and ChatGPT (version 1.7.0), Gemini and Grok (version 1.6.1) for pictures too. ChatGPT was tried with several models as the narrator and as the helper AI (full turns with status lines, suggested replies, and helper jobs such as the scene prompt) and with three of its picture models (portraits and scene pictures included); a small "nano" model is better as a helper than as the narrator, because it gets numbers such as XP wrong. OpenAI retires picture models from time to time: if the saved one disappears, the app switches to the best current model the service offers. Gemini needs a Google account with billing switched on for its picture models and its Pro models; on Google's free tier those answer with a quota error, and Google no longer offers its older 2.5 models to new keys, so pick a newer one from the model list.
  - or a **local AI** through *Ollama* (free, private, runs on your graphics card). Quality depends on your graphics card: 12 GB of video memory runs a mid-sized model well; 8 GB or less is limited.
- **Optional, for pictures:** either an online picture service (Gemini, OpenAI or Grok, billed per picture) or *ComfyUI* on your own graphics card (free; needs about 6 GB of video memory or more).

## Starting and stopping

Double-click **AI Storyteller** on your Desktop (also in the application menu). It starts the app in the background if needed and opens it in your browser. To close it, press **🚪 Quit** on the Home screen (🏠 from inside a story) and confirm; your stories are saved as you play. The right-click menu on the icon also offers **Stop AI Storyteller**. Without the icon: `./launch.sh` starts it and opens the browser, `./run.sh` starts it in a terminal, `./stop.sh` stops it. If something goes wrong, the log is `data/server.log`.

**Windows:** use the Desktop shortcut (or `launch.bat`) to start, **🚪 Quit** or `stop.bat` to close, `run.bat` to run in a window, `run-lan.bat` for phones. The log is `data\server.log`. For local models on Windows, install Ollama from ollama.com/download and run `ollama pull mistral-nemo` in a Command Prompt.

**Optional local models on Linux** (if you skipped them in the installer):

```bash
curl -fsSL https://ollama.com/install.sh | sh
ollama pull mistral-nemo      # about 7 GB, runs well on a 12 GB graphics card
```

## Before your first story: settings to check

Open **⚙ Settings** (from the Home screen or inside a story). **🔎 Find a setting** (in Settings, and at the bottom of the 🧰 panel) searches every setting by name and opens the right window at it. These are the settings worth a look, in the order I would check them. Everything else can stay at its default.

| # | Where | What to check | Why |
|---|---|---|---|
| 1 | **AI models** | **Which AI does what.** Pick the AI for the three jobs (narrator, recaps & helpers, pictures). Paste your API key if it says "needs a key". Click "Use it" on the recommendation if you are unsure. | Nothing works until a narrator is chosen. The app reads your hardware and recommends something sensible. |
| 2 | **Memory & cost → Spending limit** | Set a **per-day** (and/or per-month) dollar limit, and choose *Just warn me* or *Ask before every paid call*. | Online AIs bill by use. A limit stops a surprise bill. |
| 3 | **Memory & cost → Claude prompt caching** | Leave **caching on**. If you play in long sittings, pick the **1 hour** lifetime; if you take long breaks, tick **Keep warm**. | Caching makes long stories much cheaper with Claude. (Other services cache automatically.) |
| 4 | **📝 Story → ⚙ Story settings → Content** | **Adult (NSFW) content** is **off** by default and is set per story. | Decides whether the narrator may write explicit scenes **and** whether scene pictures and portraits may show adult content (adults only; covers and backdrops always stay safe for work). Online picture services (Gemini, OpenAI, Grok) usually refuse explicit images, so for those pictures use a local ComfyUI model. Every provider's own rules still apply. |
| 5 | **🖼 Art → Picture makers** (inside a story, or 🖼 Picture makers on the Home screen) | Check which picture service you use and press **Test: draw a small picture** on it. Choose how many reference pictures to send (default 3). | Confirms pictures work before you need them. |
| 6 | **Backup & updates** | Turn on **automatic backups** (e.g. every 3 days) and point the backup folder at **another drive** if you can. | Protects your stories if the disk fails. |
| 7 | **Local models** (Ollama) and **🖼 Art → Picture makers → Local picture generator** (ComfyUI) (only if you use them) | Decide whether the app should **load and unload local models automatically**, and after how many idle minutes ComfyUI should stop. | Frees graphics memory when nothing is using it. Off by default. |
| 8 | **Memory & cost → 💲 Usage & cost… → Prices** (only for ChatGPT, Gemini or Grok) | Add a price row for the model you use. | Claude prices are built in; other prices change too often to include, and without them their cost shows as unknown (and the spending limit can't count them). |
| 9 | **📝 Story → ⚙ Story settings → Side panel** | Choose how the side panel decides what to show (default: leave it to the story prompt). | See [The side panel](#the-side-panel). |
| 10 | **Appearance** | Optional: background and text colours, the story's text size and font, two-tone story text (dim narration, bright dialogue) and showing a backdrop on the sides of wide windows. | Comfort. One story can also have its own look. |
| 11 | **Story defaults** and **🖼 Art → Picture makers** | Optional: switch on the **avatar library** (reuse player avatars across stories) in Story defaults, and **reuse character art across stories** in Art → Picture makers. | Off by default. |

Local-model owners should also glance at **Context size** (⚙ Settings → Local models): how much text a local model reads at once. Bigger remembers more but needs more video memory. On *Automatic* (the default) each model is timed once on this computer, in under a minute on your first move with it, and gets the biggest size that stays fast; *Measure again* there repeats it. You can also fix a size yourself (8192 is safe on 12 GB). Whenever an Ollama model narrates, the app fits each request to this size, with or without Local-model mode: Ollama would otherwise cut an oversized request without saying so. The oldest turns of the recent history give way first: with the layered prompt (see [Local models on demand](#local-models-on-demand)) they are sent as one short line each, otherwise they are left out, and a note under the reply says so. Room is kept for the reply, and the reply is limited to that room. A very long story gets a bigger size instead of being refused when the size is automatic. A story prompt too big to leave any room is not sent, and the message says what size it needs: long story prompts can need 16384 or much more.

## The welcome guide

The first time the app starts, a short guide opens on the Home screen. It looks at what this install already has (stories, backups in the backup folder, saved API keys, Ollama, ComfyUI and your graphics card) and asks how you want to begin:

| Choice | What happens |
|---|---|
| **▶ Continue “…”** | Shown when you already have stories. Checks the AI choices, then opens your latest story. |
| **♻ Restore my stories from a backup** | Pick a backup `.zip`, or type where your backup folder is (for example on a USB drive), or simply your old AI Storyteller folder, and press *Look for backups*: it also looks in `data/backups/full` and a few folders below. After the restore the app reloads and the guide checks that the narrator still works here, asking for any API key the backup did not include. |
| **🏮 Try the example story** | Adds *The Lantern Market* package in one click. |
| **📝 Start from a story prompt** | Paste a prompt, load a `.txt`/`.md` file, or press *Use the example prompt*. The guide reads it (no AI used) for its length, stats and dice, and whether it is written for pictures, and you can mark it as adult content. |
| **📦 Open a story package** / **📥 Continue a story played somewhere else** | The same as the Home buttons, with the AI chosen first. |
| **⚙ Just set up the AI for now** | Only the AI choices. |

Then it suggests a **narrator** to fit the story and this computer: your current choice if it works, the recommendation, each online service you have a key for (a flagship rather than a budget model for stories with stats and numbers), and the biggest local model that runs well. For an adult story, a local model and Grok come first, since Claude, ChatGPT and Gemini often refuse explicit scenes. Choosing a local narrator offers **Local-model mode**, and a larger **Context size** if the prompt needs it. Keys can be pasted right there, and *Choose each job myself* opens the full chooser. Next comes **pictures** (text only, or a picture maker: ComfyUI first for adult stories, with a warning when a local narrator and local pictures will not both fit in video memory), then a **spending warning** (only when something you picked is an online service) and **automatic backups** (every 3 days by default; point them at another drive). Finally it opens the story, and the story's own set-up window asks who you play.

*Later* closes the guide until the next start; *Don't show again* closes it for good. Open it any time from **⚙ Settings → AI models → 🧭 Run the welcome guide again**, or from the **🧭 Start here** card on an empty Home screen.

### Moving to a new computer (or after reinstalling)

1. Install the app on the new computer ([Download and install](#download-and-install)).
2. Copy your backup to it: a backup `.zip`, or the **whole** backup folder (the `storyteller-backup-*.json` files need the `storyteller-files` folder beside them).
3. Start the app. In the welcome guide choose **♻ Restore my stories from a backup** and pick the `.zip`, or type the folder's location and press *Look for backups*, then **Restore** the newest one. (Without the guide: ⚙ Settings → Backup & updates.)
4. The app reloads and the guide asks for any missing API keys. Backups leave keys out unless *Include API keys* was ticked. If the backup named a backup folder that does not exist on this computer, the app keeps using this computer's folder.
5. Local models and ComfyUI are not part of a backup: install Ollama and `ollama pull` the same models (and ComfyUI with your checkpoints) on the new computer, then press *Re-scan* in the guide.

## Quick start (five minutes)

1. Start the app. The [welcome guide](#the-welcome-guide) helps you pick a story and a narrator; to do it by hand instead, open **⚙ Settings → AI models**, choose a narrator and paste your key, and press **Save**.
2. On the **Home** screen press **＋ New story**. Type a title and paste or write a story prompt (the world, characters, rules and writing style). Press **Create & play**.
3. A set-up window asks who you are, along with a few other choices. Check your character (see [Choosing your character](#choosing-your-character-for-a-new-story)) and press **Start the story**.
4. Press **Begin the story** (or type your first move) and press **Send**.
5. Keep playing. The side panel, memory and pictures take care of themselves; the sections below explain each one.

You do not need to fill in anything else to play. The creator's other tabs (cast, prologue, endings…) are optional.

### Choosing your character for a new story

Before a new story begins, you see your character in boxes you can edit. **What is in the boxes is what the story gets.**

- **A blank character** starts filled in with clues the helper AI reads from the story prompt (what fits this world). The name box gets one example name, with the naming style shown under it. Keep any box as it is, or change it.
- **One of my saved avatars** keeps the text it already has. With **Fill the blank sections with this story's clues** ticked (the default), the sections you left empty get this story's clues. This lets you keep one general avatar and fill in the rest for each story. Your saved avatar is not changed.
- **A character the story came with** keeps its own text. Tick the same box to add clues to its blank sections.
- **✨ Fill it in for me** replaces clues and empty boxes with details written for your character. Text from your avatar and your own typing stays.
- If clues cannot be read, press **Try the clues again**. If you press Start while they are still loading, the app asks you to press it again before it begins without them.

---

## Using the app

### The Home screen

The app opens here. Each story is a **card** with a cover picture and a short description; click it to play.

- **⋯ on a card:** set the cover (upload, or ✨ generate one from the story) and description (type or ✨ write it), open that story's **Backups**, **Export story…** (a story package, see below), or **Delete story**.
- **＋ New story:** opens the story creator.
- **Import a save:** bring over a game you already played elsewhere (see [Importing](#importing)).
- **💾 Kept saves:** copies of imported saves that you can start new stories from without any AI work (see [Importing](#importing)).
- **📦 Open a story package:** open a story package someone made (or you exported).
- **📚 Library:** your avatars, characters and species as cards (see [The Library](#the-library)).
- **🖼 Picture makers** and **⚙ Settings:** the app-wide defaults. Usage and cost (Settings → Memory & cost), storage and deleted stories, and the bug report (Settings → Backup & updates) live in Settings.

### Creating a story

**＋ New story** opens a form with tabs. Only the title and prompt are required.

| Tab | What it is for |
|---|---|
| **Basics** | Title, genre, a short description for the Home card, and the **story prompt**. 🧪 *Test this prompt* plays one sample move and checks the reply for problems. |
| **Cast** | Premake characters: name, how they look, personality, bio, and pictures. The narrator is told about them every turn. ✨ suggests a cast from your prompt. Pictures: one file per picture; the file name becomes its mood (for example `smile 1.webp`). |
| **Story start** | A **prologue** (events leading up to the story), the **opening scene**, and **suggested first moves** shown under it. ✨ can draft each from your prompt. |
| **Trackers & endings** | The side panel the story suggests, whether the narrator fills it with a hidden block, an art style and setting, and **possible endings** (hidden notes for the narrator; see [Endings](#endings)). |
| **Media** | Cover, intro/webtoon panels, backdrop picture. |
| **Options** | Which AI runs this story, adult content, replies, the world clock and dice, character sheets, checks and command buttons. They are the same switches as in [Story settings](#story-settings), so everything can be changed later. |

The ✨ buttons use the *recaps & helpers* AI. Nothing is saved until you press **Create & play**. Later, **📝 Story** opens the text of the story (Basics, Story start, Possible endings) with its settings beside it; the cast is managed in 🧰 → Cast, the pictures in 🖼 Art and the cover on the Home card.

#### Importing

- **Restart a story from the beginning** (Home → the story's ⋯ → *↺ Restart from the beginning…*): makes a separate copy that starts again at the beginning, named as you like. It keeps the setup (story prompt, prologue, opening, options, trackers, art settings, places, species, lore, story beats, your character, and the cast with their pictures) and drops what came from playing (turns, memory, side-panel values, key events, pinned facts, bookmarks, and characters the story introduced later). Your current game is untouched. It also works on **imported saves, including ones imported from text or a summary**: only the setup carries over, not the imported history, and for a story prompt the AI wrote from your text its *Where the story stands* part is left out so the copy does not start from where you ended (a prompt you wrote yourself is never edited).
- **Import a save** (Home): for a game played elsewhere. Choose a **summary** (paste your notes of what happened) or the **whole story** (paste text or load a file; the AI you choose summarizes it in parts, and the last few turns stay word for word: labelled text (`PLAYER:` / `NARRATOR:`, also You / Assistant, Human / AI, Me / GM, with or without markdown bold) keeps its last turns, and plain prose keeps its last few paragraphs as the scene in progress). You can paste a status panel to pick up exactly where you stopped. **No story prompt?** Leave the prompt empty (and pick *Paste a prompt below* in the list): the AI writes one from your summary or text (the world, the characters and how they speak, the open threads, the writing style it saw, nothing invented), plus a title, a subtitle and the player's name when the text gives it. Read it under 📝 Story, because the narrator follows it every turn. `{{user}}` in prompts from other apps works too. **Import** also reads JSON chat exports (ChatGPT, Claude, SillyTavern, OpenAI-style message lists) and ChatGPT-style "You said / ChatGPT said" transcripts.
  - **Build the character cards from this save** (a tick box under *AI helper*): the AI fills in a card for each named character (look, personality, bio, names, species and key events). A character who wears several sets of clothing gets one as their usual look and the others as separate outfits. What you already wrote on a card is kept. This costs extra AI calls.
  - **This save has adult content:** turns the story's adult setting on and asks the AI helper to carry events over as written. Everyone must be an adult, and some AI services refuse adult text.
  - **If the AI declines part of your story,** a warning names the missing parts and cards, and lets you give just those to another AI.
- **Kept saves (fork from an imported save for free):** the import window has **Keep a copy of this save**, ticked by default. When the import finishes, a copy of the result is kept: story prompt, memory, recent turns, side panel, characters with their cards and outfits, and any pictures. Open **💾 Kept saves** on Home (or a story's ⋯ → *💾 Kept save…*) and press **▶ New story from this save** as often as you like: no AI is used. (Playing the new story uses your AI as usual.) Each new story has its own files, so playing or editing one never changes the others or the kept save, and the kept save stays if you delete the original story. If opening the original for the first time makes the AI read the story prompt for scheduled events (or write suggested replies before your first move), that result is kept too.
  - Things **you** add after the import (cards, pictures, edits) are not added by themselves. Before your first move, **⟳ Update with my changes** replaces the kept save with the story as it is now. After that, **🖼 Add new pictures** copies in the new pictures and outfits of its characters, filling only empty places (a picture you have since renamed or moved into an outfit moves the same way in the kept save); nothing about what happened in play is copied.
  - **Stories imported before this feature:** use the story's ⋯ → *💾 Kept save…*. A story you haven't played can be kept as it is. A played one can be kept only if an automatic backup from before your first move still exists (the app tells you, with its date; pictures deleted since then are missing). Otherwise you need to import the save again.
  - Kept saves take disk space (their pictures are copied). They are part of full backups. Delete one in the Kept saves window; stories made from it stay.
- **📦 Open a story package:** opens a **story package** (a .zip made with 🧰 → 📤 Export in a story, or ⋯ → *Export story…* on a Home card). It contains everything the author made: prompt, prologue, opening scene and first moves, cast with pictures, suggested trackers, endings, cover, intro panels and backdrop. It never contains turns, memory, your avatar, notes or API keys. A package can also set its own XP and level scaling (how much XP each level takes); the format is in `examples/lantern-market/HOW-TO-BUILD-A-STORY-PACKAGE.md`. After importing, the app asks whether to **Start from scratch** or **Import a save** into that story.

### Playing

**Header buttons** (inside a story): the model menu (the narrator for this story), 🧰 the panel with your stories and the story tools, 🏠 Home, **🖼 Art**, **📝 Story** and ⚙ Settings. On a narrow screen, ℹ shows the side panel. The **🧰 panel** on the left starts with your **stories** (the most recent ones, one click to switch, **＋ New** to start one, **All stories…** for the rest) and then the **story tools** you use while playing: **Cast, Lore library, Avatar, Inventory, Journal, Search, Voices and Export**, with Home, Settings, **🔎 Find a setting** and Usage at the bottom (the little tab on the left edge shows or hides it; on a phone 🧰 opens the same list in a window).

**📝 Story** is one window with everything about the open story, in tabs: **Story** (its text: Basics, Story start, Possible endings), **⚙ Story settings**, **🎙 Narration**, **🧠 Memory**, **📅 Beats** and **🏁 Endings** (only when the story has endings). Moving between tabs asks before dropping unsaved changes.

#### Story settings

📝 Story → ⚙ Story settings holds what applies to **this story only**. Settings for every story are in ⚙ Settings. Where both exist, a box left empty or on *Same as the app* follows ⚙ Settings and shows the value it follows.

| Section | What you can set for this story |
|---|---|
| **Content** | Adult (NSFW) content. |
| **Replies** | Suggest three replies after every reply; let the narrator decide some of your character's routine actions (the app's own rule says only you decide what your character does; this lets the narrator write routine, in-character actions from your backstory, stats, skills and quests, while still obeying what you write); let the app draw the status line. |
| **Writing** | Creativity, longest reply, Claude's thinking and effort. |
| **Look** | Colours, text size, font, two-tone text, and the backdrop on or off. Shown while you choose; opening the story switches to its look. |
| **Side panel** | What it shows, your own trackers, editing by hand, the narrator's hidden block, and rebuilding it. See [The side panel](#the-side-panel). |
| **World and dice** | World clock, days of the week, automatic dice rolls, game difficulty. |
| **Character sheets** | Stats and notes for the people you meet. |
| **Checks** | The free format and number checks, tidying the status line, the AI rule check, and the warnings you marked as fine. |
| **Memory** | When to summarize and how much to keep word for word, the key events log, and how much character history the narrator sees. |
| **Command buttons** | Your own row of buttons above the input box. |

**Story beats** (📝 Story → Beats) are events the app sends to the narrator, hidden from you, when they are due. A beat can be triggered by a side-panel value (the Day reaching 7), a move number, your next move, or the **time of day** on the story's world clock: a part of day (*when it is night*, 21:00 to 05:00; dawn, morning, midday, afternoon and evening work the same way) or a set time (*21:00*). A part of day starts the event on your first move during it, or after the clock skips past its start; a set time starts it when the clock next reaches or passes it, so a time already gone today waits for tomorrow. Each beat happens once. Time-of-day beats wait while the world clock is off.

**Character cards (SillyTavern, Chub and others).** In **Library → Characters**, **📇 Import a character card** reads a card as a PNG picture or a JSON file (versions 1, 2 and 3; not `.charx` or WebP). The character is saved to your library for you to check: name, description (as **Bio**), personality, the picture, and **How they look** when the card has a clearly marked appearance section (otherwise write it before drawing new pictures). Add them to a story with **From the library**; **Tell the narrator about them** is ticked for imported cards so the narrator knows who they are (it adds their text to every turn). Greetings, scenarios, example dialogue, lorebooks and a card's instructions for other apps are kept with the character and written back on export, but this app does not use them, and those instructions are never sent to your narrator. To export, use the buttons in a library character's editor, or **📇 Export card…** on a story character's Bio tab: you get a PNG card or a JSON file with the saved name, looks, face, personality and bio. Key events and other things from play are left out, and hidden data in the picture (such as your picture maker's prompt) is removed. Read the bio before sharing a card, as it may mention things from your story. A card is text written by a stranger and is given to your narrator as the character's description, so skim it first.

**Narration** (📝 Story → 🎙 Narration). Choices that are added to the narrator's standing instructions for this story:

- **Voice:** point of view (you, I, he/she/they), tense, writing style, reply length, and the **language** it is written in.
- **Mood:** tone (grim, light-hearted, comedic, horror, romantic, epic, mystery), pacing, sarcasm (dry wit, snarky narrator, savage roast, mock-heroic) and fourth wall (occasional winks, the narrator talks to you, the characters know they are in a story, fully meta).
- **Play:** challenge (gentle to deadly), who moves the plot (you, the world, or both) and how much violence is shown.
- **Leave out:** things this story should never contain, in your own words.

"As the story is written" leaves a choice to the story prompt. The point of view, tense and language you pick replace the ones in the story prompt; for everything else the story's own rules and formats come first. How closely a choice is followed depends on the narrator model. The **Preview** buttons (all choices, sarcasm only, fourth wall only) ask the story's own narrator for a few lines of the story's current moment written with the choices as set right now, before you save: one small model call, nothing is added to the story. Your **standing instructions** to the narrator (**User notes**, sent every turn right after the story's memory) are a tab of the **Avatar** screen (🧰 → Avatar → User notes); the side panel's *User notes* line opens it too.

**Under the story, next to the input box:**

| Button | What it does |
|---|---|
| **Do · Say · Story** | Says how the move you type is meant. **Do:** something your character tries (the narrator decides how it goes). **Say:** words your character says out loud (quotation marks are added for you; if you type your own, anything outside them is treated as what your character does meanwhile). **Story:** narration that happens in the story, such as a storm arriving; it never triggers an automatic dice roll. The choice stays on until you tap it again, and each story remembers its own on each device. With all three off, your move is sent just as you typed it. It does not apply to Continue, Improvise or Out of character, and picking a suggested reply switches it off because suggestions are already written out in full. Like any instruction to an AI, how closely it is followed depends on the narrator model. |
| **↩️ Undo** | Removes your last move and the reply. |
| **🔄 Retry** | Undoes the last reply and asks again (🔄▾ under the reply opens the same window). You can add a note on what should change, and pick **another model for this try** (for example when the narrator refused or would not write the scene); the story keeps its own narrator. |
| **⚖ Compare** | Sends your next move to two AIs at once and lets you keep the reply you prefer. |
| **▶️ Continue** | The narrator carries the story on by itself from the prompt, characters, world lore and the last few turns, and stops where you need to act. Anything you typed is used as a hint. |
| **🎲 Check** (in ⚡) | The app rolls a d20 + the stat's bonus against a difficulty. How much a stat is worth depends on the story's **game difficulty** (set in 📝 Story → ⚙ Story settings → World and dice, and asked with the first dice question): **Easy** for everyday life (stats 1 to 10, 5 is an ordinary person, +2 a point, so 1 is very hard to pass and 10 almost never fails), **Normal** for tabletop style (10 is average, +1 per 2 points) and **Hard** (a stat of 5 is average, +1 a point; above 10 it eases off, +3 per doubling, so high-level stats still matter; the original setting, which stories keep unless you change it). The number to beat is (easy 8, medium 12, hard 16, very hard 20, heroic 24) and sends your move with the result; the narrator must narrate that outcome and cannot change it. **Automatic rolls** are set in 📝 Story → ⚙ Story settings → World and dice: if your story prompt mentions rolls, checks or dice, the app rolls by itself when your move is a risky action that fits one of your stats (dodge → Reflexes, shoot → Aiming, lift → Strength…); otherwise only when you press 🎲. It can also be set to never roll. A roll is shown under your move. |
| **⚡ Quick** | Adds a one-off instruction to your move: "shorter", "slow down", "don't decide for me"… It also holds the story commands: **▶ Continue**, **⚔ Continue the fight** (the narrator keeps a battle going with initiative; tick *narrator may act for me* to let it choose your character's actions too) and, only in stories with Adult content on, **🔞 Full adult scene** (a fuller instruction for narrator models that fade to black or skip intimate scenes; press it to attach it to your next move, or tick *every move*). Commands are sent with that request only; Retry sends them again. |
| **💡 Suggest replies** | Writes three possible moves for you. Pick one to copy it into the input box, edit it if you like, and send. They disappear when you pick one and reappear (freshly written) when you next scroll to the bottom; × stops that. |
| **🎨 Illustrate** | Draws a picture of the latest reply. |

**Free checks (no AI, no cost).** With *Tidy each reply's status line* on (📝 Story → ⚙ Story settings → Checks), a doubled status line is reduced to one and a misplaced one is moved to the end when the prompt says it is the last line (noted under the reply). The free check also flags a character the side panel says is dead speaking, a name that looks like a misspelling of a cast member, and an eye or hair colour that contradicts the character's card. **Art → Style & options** has two free options that skip an AI call: *Build scene picture prompts in the app* (from the reply's portrait tags, place and most active sentence) and, for the Right-now card, *Fill the card from the narrator's portrait tags only*. The automatic background no longer asks the AI when a place tag, the Place tracker or the reply's opening words name a known location, and a reply that only mentions the player makes no key-event AI call.
Under each warning, **This is fine** stops this story from showing it again, for things the story allows (a character who comes back, for example). The same warning with different numbers counts as the same one; another character, label or colour is still reported. **Undo** is offered right away, and 📝 Story → ⚙ Story settings → Checks lists everything you marked, with **Warn again**. The optional AI rule check is told about them too, though an AI may still word a thing differently.
Also without AI: after every reply the app checks the format and numbers itself when your story prompt shows a status line (printed twice or not last, labels missing, Day, XP or Lives moving the wrong way, XP past the next level, stat points changed without you spending them, a number change with no status line) and shows flags under the reply with a one-click fix (switch it off under 📝 Story → ⚙ Story settings → Checks). Notifications such as *Level 3 reached*, *Life lost*, *Feat recorded*, *Merit +2* and *XP +80* become **key events on your character's card** automatically, and the ⚡ bar offers **suggested moves** built from the scene (talk to whoever is here, go to a Place, your active quest, spend points). The Cast screen offers to **merge characters that are probably one person** ("Ann" and "Ann Marsh", a name with and without a title, near-identical spellings).

**When the AI refuses a move.** If the narrator's service declines a request (a safety or content-policy refusal), the message under your move names the service and model and gives **the reason the service itself gave** (or says it gave none: the app never makes one up). Below it you can send **the same move** to another model: **💻 Retry on this computer** (your first Ollama model, when you have one), any other model in the list, or **💻 Local only…** to move the whole story to this computer. Only that one move goes to the other model; the story keeps its narrator. If the memory writer refuses, the move still goes ahead and the summary is tried again next move. Other failures (a service that is down, a bad key) offer the same retry.

**While a reply is written,** the page stays where your move starts, so you can read at your own pace; a bar above the input shows "Writing…" and then "✓ Finished writing" with a *Jump to the end* button.

**Hover over any turn** for its tools: 🔊 read aloud (uses your browser's own voices, so quality depends on what is installed: on Linux the default engine, espeak-ng, is robotic but clear; set voices under 🧰 → Voices), ☆ bookmark, ✎ edit the text, ⑂ **branch** (copy the story up to your move so you can try a different choice), 🔄▾ retry the last reply, with a different AI if you like, and … continue a reply that was cut off.

**Status lines** a story prints are shown in a small box, apart from the narration.

**🧰 → 🔍 Search** finds text in the story and lists your bookmarks.

### The side panel

The panel on the right shows what the story has established: the scene, you, and each character (status, a slider for how they feel about you, bonds…). Values change only when a reply causes it; changed values are marked and **hovering shows Before → After**. The panel's data is also given to the narrator before each reply so it stays consistent.

You choose how it decides what to show (**📝 Story → ⚙ Story settings → Side panel**; the default for new stories is in ⚙ Settings → Story defaults):

- **Leave it to the prompt author:** shows what the story prompt's own status panel provides.
- **I choose the fields:** only the fields you tick (day, time, place, situation) and the trackers you add.
  - **Your own trackers:** under the ticked fields, press **＋ Add a tracker**. Type a name (say *Hunger* or *Gold*), choose where it lives (**You**, **Scene**, or **Each character**) and how it looks: a **slider** (a gauge with a from/to range), a **number** (with an optional unit), a **status** (one label from a list you write) or plain **text**. A short note on what it means and what changes it (up to 350 characters) helps the AI. Not sure which type fits? Press ✨ and the helper AI suggests the type, range and meaning from the name. There is nothing to configure afterwards: after each reply the helper AI updates your trackers, fixes any value that doesn't fit (for example words in a number), and a tracker added mid-story is filled in from what has already happened. Your trackers travel with the story when you export it.

  **World clock (optional, per story):** 📝 Story → ⚙ Story settings → World and dice → *World clock*: *Let the story prompt decide* (on when the prompt talks about a clock or times of day, or the story has a Time value or tracker), *On* or *Off*, with the time a day starts at and the minutes each reply moves time on by. The app keeps the in-world time, shows it in the side panel's Scene section (click it to set the time by hand), resets it when the Day changes, adopts a Time the narrator prints itself (for a time skip), and tells the narrator the time each turn so light, meals and curfews stop drifting. If you switch the clock on partway through a story (or bring one in that is already under way), it starts from the latest time the story shows in a status line, a scene header or the side panel, not from the day's starting time.

  **Quest deadlines:** a quest notification that says *Deadline: Day 9* is remembered; the quest shows a ⏰ badge, the narrator is told when it is due today and when it is overdue (to resolve it as failed unless the story shows it done), and it is forgotten when the quest ends.

  **Points you spend (optional):** for a **Number** tracker (say *Points*), *spend points on* takes a list of stats and skills (for example `Strength, Stamina`) and an optional *max*. The side panel then shows a **⭐ N points to spend** box and **+** buttons next to those stats; the app does the arithmetic, and the narrator is told the final numbers with your next move and **never assigns points itself** (if it prints the old numbers, the app puts the right ones back). A new game opens an **assign window** before the first move, with starting values and points read from your avatar sheet (for example "Strength 8, Reflexes 6… Free points to assign at the start: 5"); the window can **add a skill** (for example one your class gives) that points can be spent on, and you can take back points you spent since your last move. Retry sends the same spend again.

  **Turn counter (optional):** for a **Number** tracker, *counts replies since [another tracker] changes* makes the app count the narrator's replies since that tracker (for example **Day**) last changed, so you get a *Day turn* that never depends on the narrator counting; it starts again at 1 on a new day. The narrator is told the number each turn (so a story prompt can say "a day lasts 3 to 12 turns"), and the app overrides any number the narrator prints for it.

  **Quest log (optional, any story):** choose the type **Quest log (tab)** for a tracker and the side panel gains a **Quests** tab. Each quest is one line with its progress; click it to open its objectives, reward and status. When the story completes a quest it stays, marked completed with its reward, for one turn, then clears. Tell the narrator in your story prompt to announce the completion and hand over the rewards in that reply.

- **Let the AI decide:** the AI reads the story prompt, picks what is worth tracking (shown in settings), and updates it after each reply.

**Panel tabs.** The usual tabs are **Status**, **Relations**, **Cast**, **Items** and **Quests**; each appears once it has something to show. Press **⚙** at the top of the panel to change them for this story (📝 Story → ⚙ Story settings → Side panel → *Tabs*), or set them for every story in ⚙ Settings → Story defaults → *Side panel tabs*:

- Tick the tabs you want, rename them, and move them with ↑ and ↓. The line under each tab says what is on it.
- **What it shows** chooses the contents: your card, the world clock, the scene, your stats, relationship bars, character details, character sheets, the inventory, item trackers, the quest log and finished quests. In a story's own tabs you can also pick single trackers (*Only some*).
- **＋ Make a tab** adds a tab of your own, with any of these contents and, if you like, a text of yours.
- The tabs change only what you see. The narrator still knows every value.

When the tabs do not all fit, the ‹ and › arrows at the ends of the row move through them. The ▾ button minimizes the panel to just the tab strip; click it again, or any tab, to open it. The panel scrolls when the content is long.

**Editing values by hand (optional, per story):** tick *Let me edit the side panel's values by hand* (same place), then press ✎ at the top of the panel. Your changes are kept, and the narrator is told about them.

**Let the app draw the status line** (optional, per story, off by default; 📝 Story → ⚙ Story settings → Replies): for stories whose replies end with a status line or block, the app writes it instead of the narrator, using a small helper AI to see what changed. This makes the narrator's replies shorter.

*Re-read the story and rebuild* (📝 Story → ⚙ Story settings → Side panel) forgets the panel's values for the story's own trackers and reads them again from the whole story, which corrects a panel that went wrong.

### Memory

The narrator reads your story prompt, the **memory** (a summary of older events) and the most recent turns every time. When the history gets long (default: over 24 messages; ⚙ Settings → Memory & cost, or for one story 📝 Story → ⚙ Story settings → Memory) the oldest turns are folded into the summary automatically. The summary is laid out as a short status paragraph plus a numbered list of events in order; an update only writes the new entries and the app appends them (it does not rewrite the whole summary each time, which is faster and cheaper). With Claude's prompt cache warm, an update may wait a few extra turns, since changing the summary makes the next reply pay to write the cache again.

**Character memory** (Settings → Memory & cost, on by default) keeps each character's story with that character: their key events are saved on their card (see Cast) and sent to the narrator only while they are in the scene (named in your latest move or the narrator's reply). That lets the shared summary stay short (plot, places, items, open threads) and the narrator still know who did what. Pick how much of each character's history it sees (Small, Medium, Large). When a character's log gets long, the helper AI condenses the older entries by itself; your own entries are never touched. The first time an old-style summary is updated, its "Key characters" part moves onto the character cards (a backup is saved first).

**📚 Lore** (🧰 tools panel → 📚 Lore library, or from 📝 Story → Beats) keeps facts about your world (a place, a faction, a rule, a character's history). An entry is sent to the narrator, hidden, **only when one of its trigger words** appears in your move or the last two turns, or always if you tick *Always send*; at most 8 entries and about 3,500 characters go with one move, most important first. No AI is involved. A *Test* box shows which entries a sentence would trigger. Entries are saved with the story and **included in story packages** (a game updated from a package gets only the entries it does not have yet).

**✨ Fill the whole sheet (character page → Bio):** reads the story so far and suggests every box of a character's sheet (how they look, personality, bio, names and forms of address, also called, species), and can rebuild their key-event log. **Do not use it early in a story:** the AI only knows what the story has shown, so early on it guesses, and a saved guess becomes a fact the narrator repeats every turn. The dialog shows how many replies there are and how often the character appears, warns (and needs a confirmation) below 15 replies or 5 appearances, lets you fill only the empty boxes or every box, and shows each suggestion beside what is there now. Nothing is saved until you press Apply on the boxes you ticked.

**Turn digests and matching older events** (Settings → Memory & cost → Turn digests, on by default) keep long stories (100+ turns) cheap without losing details. After each reply the helper AI (the same call that logs key events) also writes **one line about the exchange**: where, who, what changed, promises, items. The memory summary is then written from those lines instead of the full replies. Each turn the app also looks (in code, at no cost) for older digests that share names, places or items with your newest move and the narrator's last reply, and reminds the narrator of up to five, so a promise from turn 12 comes back when turn 140 touches it, even though the summary squeezed it. A story played before this can get its older digests under **📝 Story → Memory → One-line digests of older turns**; with Claude that can use the cheaper **batch service** (half price, a few minutes). The list of mood and place pictures the narrator may use is also sent once in the cached part of the prompt, and only newly drawn pictures are added later.

**📝 Story → Beats** is the story's own schedule of key events (a day-by-day calendar, an exam, an attack, a reveal). The first time a story is opened, the helper AI reads the story prompt for them (Beats → *Read the story prompt* reads it again), and the app keeps them. Each has a trigger tied to the side panel ("when **Day** reaches 7"), to your move count ("at move 12") or "on my next move". When it is due, the app adds it **invisibly to your next move** so the narrator works it into the story at a fitting moment, and keeps reminding it for a few moves (you choose how many); nothing is added to the story text or to what you type. It also tells the narrator, hidden, what comes next so the story leads toward it and does not drift off the plan (switch that off if you prefer). It is on by default; every event is **hidden behind a blur** until you tap it or press *Show all*. You can edit, skip, delete or add your own events (choose a side-panel value, a move number, or the next move), and *Send again when due* replays one. If a calendar jumps ahead, at most two events go out per move. Beats travel in story packages (never which have gone out), and the Continuity check also reads them to flag a story that has drifted from its plan. Reading the prompt costs one small helper call.

**Command buttons.** A story can have its own row of buttons above the input box (📝 Story → ⚙ Story settings → *Command buttons*, one per line as `Label | what it sends`). A button sends its text as your move, or with `@edit` puts it in the box for you to finish, or, written as `Label | @points`, opens the stat-points window (the app does the arithmetic, no AI call). A story package carries its buttons, so a game can offer *Status*, *Shop* or *Assign points*. With a local narrator (Local-model mode or 💻 Local only), the app itself shows *Quests*, *Status*, *Skills*, *Relationships*, *Map* and *Inventory* from what it keeps, right away and without moving the story; other commands listed in the story prompt are answered by the narrator with just the list.

**Choices in a story (branching).** A story can track a choice with a status tracker (for example *Route: home first / explored first*) and tie a story beat to its value (*when Route is home first*): each beat then fires once, for the path the player actually took. A story's own trackers can also have a start value.

**📝 Story → Memory** lets you:
- **Edit the summary** yourself (it is the only record of older events, so mistakes get repeated).
- Add **pinned facts**: corrections that override everything ("Mara is left-handed").
- Run a **🔎 Continuity check**: the AI reads every turn (plus the rules, cast cards, pinned facts and summary) and lists real contradictions: looks, ages, places, timeline, items, injuries, deaths, who knows what, broken rules. Deliberate changes are kept. Each problem comes with the smallest repair; tick the ones you want, and the app makes them (old wording stays in the turn's edit history, a backup is saved first), pins the corrected fact, and checks again. Problems with no safe repair are left for you. It reads the whole story, so on a paid AI it costs real money (the dialog shows the size first).
- **Rebuild** the summary from the story's turns.
- Open this story's **Backups**: the app saves a copy before every summary, memory edit, turn edit, restore and delete, and every 5 turns (the newest 40 are kept). Restore any of them.

### Journal, inventory and reading aloud

- **📖 Journal** (🧰 panel): a "Previously…" recap, the story so far, and a timeline of key events, finished quests and bookmarks. After a long break, a "Welcome back" card offers a recap.
- **🎒 Inventory** (🧰 panel; off by default, per story): items with a quantity, an effect and an equipped mark. The narrator reports what you gain, use or lose and the app does the counting. It can also read your items from the story so far.
- **Read aloud:** 🔊 on a turn uses your browser's voices. For more natural speech, open **Read-aloud voices** (🧰 → Cast → Cast tools → Voices) and download the optional **neural voices**, which run on your computer. Each character can have their own voice.

### Cast, pictures and the player

**🧰 → 🎭 Cast** has tabs for **Characters** (a card each), **Relationships** (how each character feels about you over time), **Gallery** and **Intro**. Click a character for their tabs: **Bio** (looks, personality, bio, and *Tell the narrator about them*), **Key events** (a log the app fills in after each reply and condenses when it grows long; you can edit it; it is what the narrator is reminded of when they are in the scene) and **Images** (all their pictures, drawing, redrawing, uploading, and their *picture tags* for tag-style picture models, which you can read, edit or have rewritten), plus **Sheet** when character sheets are on.

- **Pictures and moods:** each character can have several pictures named for a mood (`normal 1`, `smile 2`, `combat 3`…). The narrator is told which exist and shows the best match above that character's lines, so existing pictures are always used first. Only when no mood fits can it ask for a new one, and nothing is drawn unless you press **＋ Draw**.
- **🎲 Make up a character:** a character's page has a *Make up a character* box. The AI makes up their looks, personality and bio (and a name, if there is none) to fit the story's world, for someone the story has not described or a brand-new character. Type an optional idea ("a grumpy old blacksmith who owes the guild money"). *Fill the empty boxes* keeps what you typed; *Make them all up again* rewrites them. Nothing is saved until you press Save, and for a character the story never mentions *Tell the narrator about them* is ticked so the narrator knows who they are. The art offer for new characters has a **🎲 Make one up** button, and the story creator's premade cast has one per character. It works with local (Ollama) models too.
  - **Automatically (opt-in):** 🖼 Art → What gets drawn → *Make up a description for new characters the story does not describe*. When the story adds a character with no looks, the helper model makes them up after the reply (and their personality and bio, if empty). Their page marks the looks as made up. Characters you made yourself are never changed.
- **Characters without pictures:** a banner offers to make them. *Review…* lets you edit the description, add notes, and draw 4 options to pick a face; then the app can draw a set of moods in the background.
- **Cast tools:** import a folder of portraits, find characters without art, suggest a cast from the prompt, **group characters** (extras such as guards or zombies show as one card), and **Voices** for reading aloud (all under *Cast tools* at the bottom of the Cast screen; Voices is also in the 🧰 panel).
- **Species and picture makers:** a character's page has *Species* (empty = human) and *Picture maker*. The first picture drawn for a new species becomes its reference, so later members of that species share its look but keep their own face. A species can keep several reference pictures (a general look, a male and a female one, daily clothing and combat clothing: see **Species** below). For non-human characters choose **FLUX.2 klein with reference pictures** (the same model as the optional backgrounds maker); other ComfyUI checkpoints draw them from text only. Species traits, options and their default maker are under 🖼 Art → *Species & makers…* (see **Species** below).
- **Other names and private names:** a character's page has *Also called* (so a nickname counts as the same character everywhere, and a duplicate can be merged into the real character) and *Names and forms of address* (which names or titles each person uses for them, and who may; sent to the narrator every turn).
- **Character sheets (optional, per story):** switch on *Character sheets for NPCs* in 📝 Story → ⚙ Story settings (or in Options while creating a story; the top of 🧰 → Cast says whether they are on). Each non-player character then gets a 📋 *Sheet* tab with stats you choose (or a ready-made set), notes and a picture of your own. The narrator is sent a character's sheet when they are in the scene and, unless you untick it, keeps the numbers up to date. Sheets also show in the side panel's Cast list and the Art menu, travel in story packages, and can be kept in the Library.
- **🧰 → Avatar:** your character's sheet (name, gender, age, appearance, personality, background, abilities) and a **Draw 4 options** button that draws your avatar from the sheet (you pick one). Its second tab, *User notes*, holds your standing instructions for the narrator. Everything else about pictures lives in **🖼 Art** (below).
- **Fitting the story's world:** every picture the app generates is told the story's *setting* (a short description of its world, written once from your prompt; editable under 🖼 Art → Style & options), so characters are dressed to suit it.
- **🖼 Art** (header): every picture tool of the open story in one place. *Overview* shows each kind of picture with its status and opens its tool: characters (Cast & pictures, art for new characters, gallery), your avatar, **Places** (fixed pictures of rooms the story returns to; the narrator shows them with a tag), **Backgrounds**, the Home-card **cover**, intro panels, scene pictures and the picture settings. *Style & options* holds the art direction, the setting, the negative prompt and every picture switch (auto-illustrate, a scene picture most turns and whether scene pictures show under the reply, as a banner above or below the narration, or in the side panel's "right now" card, exact moods, new-character art, automatic background and its dramatic-moment variants, the side panel's "right now" card). *Backgrounds* draws, uploads or removes the story's backdrop and holds the switches for the **automatic background** (the helper AI says where each scene is; a Places picture, an earlier background or a newly drawn one is shown) and **dramatic-moment backgrounds** (alarm, fire, battle…). *Picture makers* holds the picture services, the mood lists and the optional separate maker for backgrounds and places. Covers, avatars and Places pictures all draw four options to choose from. Every screen opened from the Art menu has a **← Art menu** button to come back. Other switches in *Style & options*: **extended mood set** (new characters get the longer set of moods, and from the second turn on the narrator is reminded to use the whole range instead of mostly normal and smile) and **ask for exact moods**.
- **Export:** 🧰 → 📤 Export gives a text file, an illustrated page, a story package, this story's automatic backups, and a one-click whole-app backup.
- **Avatar library** (optional): save several player avatars and reuse them in any story; each story uses one. Each can have a **private tag** (such as "Base") to tell versions apart; the story never sees it. **Save to library** inside a story replaces the saved avatar it came from, so the app asks first if the two differ. **Reuse character art across stories** (optional): borrow a character's pictures from another story as a face reference; the new story's own art style still applies.

### A character's pictures: outfits, places and the picture bin

On a character's **Images** tab:

- **The buttons on a picture** let you draw it again, rename it, copy it to another expression or action, remove it, or add a video. **📝** shows the exact prompt it was drawn from, so you can change the words and draw again. **☆** makes it the character's **cover**, the picture on their card and in the side panel.
- **Earlier versions:** redrawing a usual picture keeps the old one. You can switch back to it, or keep it as a numbered picture (`smile 2`) so the app uses them in turn.
- **Outfits** (turn on under 🖼 Art → Style & options; off by default): describe an outfit, then draw or upload pictures of the character in it. *Wearing now* sets the outfit, and the narrator can change it. Pictures that show an unclothed body have no outfit versions.
  - **Drag a picture onto an outfit** to move it there; its video goes with it. Hold **Ctrl** to copy the picture instead (without the video). You can also drop picture files from your computer. This needs a mouse.
  - Drawing an outfit picture again **replaces** it (the old one goes to the picture bin).
- **Pictures at places:** draw or upload versions of a character at each of the story's places, also in a chosen outfit.
- **Extra pictures:** pictures you saved without a name yet. Assign an expression or action to one later.
- **Counts and deleting:** each outfit and place shows how many pictures it has. You can delete a whole category, outfit or place at once.
- **Gallery:** on a character's Images tab, **🗂 Gallery & select** shows all their pictures together. Filter by outfit, place, expression or action, earlier versions or video, tap the ones you want, then **Move**, **Copy** or **Delete** them in one go (this also works on phones and tablets). Nothing is replaced: a name that is already taken gets a number. Videos move with their picture but are not copied.
- **Missing pictures:** **📊 Missing pictures** (same tab) is a chart of their expressions and actions against usual clothes, outfits and places. Press **＋** on a gap to draw it, or **Draw** at the top of a column to fill all its gaps (it asks first; paid picture services charge for each picture). Under **Rows** you can pick a whole set to see what is left to draw. Drawing continues if you close the chart, and **⏹ Stop pictures** cancels it.
- **Compare before replacing:** when a redraw, upload or copy takes the place of a character's picture, the old and new one are shown side by side. **Use new** (the old one is kept: under Earlier versions, or for outfit and place pictures in the picture bin for 30 days), **Keep old** (the new one goes to the bin) or **Keep both** (the new one gets a number). Closing the window uses the new one. Turn it off with **Compare after replacing** on the Images tab (remembered on that device).
- **Picture bin and Undo:** character pictures and videos you remove, and outfit or place pictures you replace, are kept for 30 days. Press **Undo** on the bar that appears after removing something, or open **🗑 Picture bin** (the Images tab or the 🖼 Art menu) and press **Restore**. *Storage & deleted stories* (Settings → Backup & updates) shows the bin's size and can empty it. The bin does not cover scene pictures, covers, avatars, place backgrounds, species, intro or library pictures, and it is not part of backups.
- **Same face with Anima models (optional):** if the Anima Ref Adapter add-on and its file are installed in ComfyUI (not included; non-commercial licence), a *Same face* section appears under 🖼 Art → Picture makers. Switched on, local Anima portraits copy the face from the character's `normal 1` picture. This also covers **Right now** pictures and scene pictures that show one character: only the head from `normal 1` is copied there (set the cut on the character's Bio tab), so clothes and action still come from the story. Adult, undressed or sensual pictures, and pictures with more than one person, are drawn without it. Matched pictures can look a little paler, and a likeness is not guaranteed.

### Videos (moving pictures)

A picture can have a short looping video that plays wherever the picture is shown. The still picture is kept.

- **Add your own:** press 🎞 on a picture and choose an MP4 or WebM file (up to 80 MB).
- **Make one:** press **🎬 Animate**. This needs **ComfyUI** on your own computer with a video model; the online picture services cannot do it here. A video takes a few minutes. You can say what should move and how strongly.
- **Many at once:** **🎬 Animate all** works on one character (their Images tab) or the whole story (🖼 Art → Videos). *Animate every new picture automatically* (off by default) does it as pictures are drawn. **⏹ Stop pictures** also cancels waiting videos.
- **Switching back:** show the still picture or the video at any time. Replaced videos are kept (up to 10 per picture) and listed under **Earlier videos**.
- **Removing:** pressing **×** on a picture that has a video asks whether to remove only the video or both. For story pictures, what you remove goes to the picture bin.
- **Setup** (🖼 Art → Picture makers → **Video generation**): leave the workflow box empty to use the built-in one for your video model (MiniMax H3 or Wan 2.2; the Wan 2.2 one has not been tested), or import your own ComfyUI workflow, and choose the video model, LoRAs and motion strength. Stories with adult content on have separate **Adult (NSFW) videos** settings.
- **Workflows with their own prompt box (img2vid style):** if your imported workflow keeps its prompt in a text box wired into the image-to-video node, with a Seed node, a Resolution Selector and a Timeline, the app finds those boxes and fills them in for each clip: your prompt, a new seed, the picture's shape and the clip length. The workflow you saved is never changed. If the box already holds a long, structured prompt, the ✨ draft button uses it as the example to follow.
- **Your own full prompt** (adult stories): the 🎬 Animate window has a *Full video prompt* box, saved for that picture and used every time it is animated. **✨ Write a draft** has an AI look at the picture and write one for you to edit; choose that AI under Video generation → *AI for the ✨ draft button* (empty = the story's narrator). Making a video never calls an AI by itself.
- **Ready-made prompts (your own):** for adult picture types such as positions and finishes, you can keep a ready-made prompt per type as a text file in `data/video_templates/`, named after the type with hyphens (`riding-cowgirl.txt`). Write `{{subject1}}` where the pictured character goes: the app fills it from their card (an adult age the card states, their looks and the story's art style). No AI is called. None come with the app.
- **Adults only:** a ready-made prompt is used only when the character's card states an adult age (for example "Woman, 24, …"). A character whose card says they are under 18 never gets an adult clip.
- **LoRA sliders:** with such a workflow, the Animate window shows a strength slider for each LoRA in its Power Lora Loader that ComfyUI really has. LoRAs ComfyUI doesn't have are switched off in what is sent. Your slider settings are remembered.
- **Clip length for adult videos:** 10 seconds by default (Adult (NSFW) videos → *Clip length*), for workflows that have a length box.
- **New or older prompts:** *Video prompt style* (Adult (NSFW) videos) chooses between the new prompts above and the older short prompt with the built-in workflow for every clip; the Animate window can change it for one clip.
- Full backups include your video prompts, slider settings and `data/video_templates/`.

### The Library

The **📚 Library** button on the Home screen (and the Cast window's *From the library*) keeps what you want to reuse in any story, in three tabs of **cards**. Click a card to open it for editing; inside a story each card also has **Add to story** (or **Use here** for avatars), which gives the story its own copy.

- **Avatars:** player characters (a sheet and a picture each). Each story uses exactly one.
- **Characters:** characters made once with a description, a face in words and a picture; the picture becomes their face reference in the story that adds them.
- **Species:** a species with its description, story traits, picture maker, LoRA, **options** (below) and **reference pictures**: a general look, a **male** and a **female** picture (a species of one sex, set under *Gender of this species*, has just that one), and its **daily clothing** and **combat clothing**. Each picture can be uploaded, copied from a character, or drawn (pick one of 4). A new character without pictures of their own is drawn from tiny copies of the picture of their sex (guessed from how they are described) and of the clothing (combat clothing for fight pictures); a fight picture of a character who already has pictures also gets the combat clothing picture. The library and story packs keep all of them. **Save to library** on a species card in a story keeps it here (a confirmation appears next to that card's button); **Add from library…** on the Species screen and **Add to story** here bring one into a story, asking before replacing a species of the same name.

### Species

🖼 Art → **Species & makers…** lists every species of the open story (Human too). The first picture drawn of a species becomes its reference, and **🎨 Draw** draws four typical members to pick from. Each species also has these options, all optional, all added to the picture prompts of every member (portraits, scene pictures, the right-now card and reference redraws):

| Option | What it does |
|---|---|
| **Description** and **story traits** | What is true of the whole species: looks for the pictures, and abilities, weaknesses and customs for the narrator. |
| **Colour palette** | The colours the species is drawn in. |
| **Clothing style** | What it wears every day. |
| **Combat clothing** | What it wears in fights: used instead of the clothing style in the Actions pictures and in scene pictures of a fight. |
| **Words to keep out** | A negative prompt for this species' pictures (in a scene picture only when everyone in it is that species). |
| **Gender** | Any (both sexes), female only, male only, hermaphrodite only, unisex only (no male or female distinction) or other only with a note. The picture prompts get the matching words and subject tags (tag-style prompts drop tags that say a different gender) and the narrator is told. |
| **Picture maker and LoRA** | A maker and a LoRA (with strength and trigger word) used for the species; the LoRA list shows the files that work with the chosen maker first. |

**✨ Fill everything from the story** drafts all of these from the story prompt and the species' members; boxes it has nothing for stay as they are. The narrator and the helper that spots new characters know these options too: a new non-human character is filed under its species, and a new species can be described in one hidden tag the first time it appears; a species added without a description is filled in from the story after the reply. Nothing you wrote is overwritten.

### Pictures and backdrops

Pictures are made by a separate picture AI (online, or ComfyUI on your computer). Claude cannot draw. Scene pictures appear when you press 🎨 (or automatically, if you turn on *auto-illustrate*). The picture service and its settings are under 🖼 Art → Picture makers.

**Art styles you save.** 🖼 Art → Style & options has an **Art style** list (choosing one applies it to the story at once) and **Save this story's whole picture look as a style…**, which keeps the art direction and avoid-words, picture shapes and sizes, the picture maker with its LoRAs, extra words and prompt style, the adult-picture maker, the backdrop maker and each picture category's wording, so any story can start from the same look. A story remembers its last style and keeps it up to date as you change its adult-picture settings. LoRAs and extra words belong to the model, so applying a style changes them for every story that uses that model.

**The adult picture maker is per story** (🖼 Art → Picture makers → Adult (NSFW) pictures, shown when the story has adult content on): the maker, its extra words and each model's own settings save as you change them. A story that has not set its own uses the default chosen in Picture makers with no story open.

**LoRAs sorted by model.** The app reads each LoRA file's header to tell what it was trained for (SDXL / Illustrious / Pony, Chroma, FLUX.1-style, FLUX.2 klein, Anima or Krea 2). Wherever you pick a LoRA (a species' LoRA, a character's face LoRA, a picture maker's LoRAs) the ones that work with the chosen maker come first, FLUX.1-style ones are marked as partly working on Chroma, and the rest are grouped by the model they are for.

**LoRA trigger words.** Most LoRAs only show their effect when certain words are in the prompt. When you press *Add* on a LoRA (in a checkpoint's settings, the adult picture maker, the video settings) or choose one for a character's face or a species, the app reads its trigger words from the LoRA file itself (its header, or a notes file beside it) and writes them on the line: `name.safetensors @ 0.8 | trigger words`. The app then puts them first in every picture prompt made with that LoRA, and in the motion prompt for video LoRAs, without doubling words already there. Check the words it filled in (a guess from the training tags is marked in the box's tooltip), change them, or write `| none` if a LoRA needs none. A LoRA line you wrote without any `|` still gets its trigger words when the file states them outright.

**Backdrop:** Settings → Appearance (or a story's own Look) switches on showing a picture on the **sides of a wide window**, with the centre keeping your colours; it never scrolls. 🖼 Art → Backgrounds draws it from the story's setting or the latest scene, lets you upload one, and can have it follow the scene automatically. A second, separate picture maker for backgrounds and places (for example the free **FLUX.2 klein** model in ComfyUI, which draws scenery well; it is a download of about 12.5 GB) can be switched on under 🖼 Art → Picture makers; characters, scene pictures and covers keep using the maker you chose.

**Right now picture:** under the live picture in the side panel, **↻ Redraw** draws it again, and **💾 Save…** keeps it as one of the character's pictures or puts it in their Extra pictures.

**Scene pictures** can show under the reply, as a wide **banner above or below the narration**, or in the side panel's **Right now** card, which shows who you are talking to (picture for their current mood, what they are doing and wearing) in place of your avatar. In the side panel the newest scene picture is shown, with **‹ ›** above it to look back through the older ones (it says which scene and turn you are on, and **Latest** jumps back). While you are looking back, a newly drawn scene does not pull you away from the one you are viewing. **Places** (🖼 Art → Places) are fixed pictures of rooms the story returns to again and again; the narrator shows one with a tag when a scene starts there.

### Endings

A story can list **possible endings** (the creator's *Trackers & endings* tab, or 📝 Story → Story → Possible endings). They are hidden notes: the narrator may drift toward one when your choices lead there, and never reveals them. **📝 Story → Endings** (spoilers!) lists them and lets you ask the story to work toward one.

### Choosing the AI for each story

Each story has up to four AI jobs: the **narrator** (writes the story, so quality matters most), **recaps & helpers** (summaries, bios, condensing: jobs where a cheaper AI is fine), an optional **small helper** (the short jobs after every reply: key events, new characters, side panel, the background place check, suggested replies and picture prompts; a cheap or local model is fine, and "same as recaps & helpers" is the default) and **pictures** (chosen under 🖼 Art → Picture makers). Settings → AI models shows what is available (the models your keys can use, local models, ComfyUI) and recommends for your computer. The model menu in the header changes the narrator for the current story.

### Costs and limits

**Usage** (Settings → Memory & cost → 💲 Usage & cost) shows tokens and **estimated** cost by story, job, model and day. Local models and ComfyUI cost nothing. Online prices are estimates from a price table (Claude built in; add others under *Prices*). The **spending limit** (Settings → Memory & cost) warns you from 80% and either just warns or asks before each paid call once reached (you can still send "this once"). Calls without a known price count as zero.

### Local models on demand

**Settings → Local models** (off by default) can load your Ollama model when you open a story and unload models nothing uses. **🖼 Art → Picture makers → Local picture generator (ComfyUI)** starts ComfyUI when pictures are needed and stops it (or just frees its memory) after it has been idle for the time you choose, and has its start command. If video memory is short when a local picture is about to be drawn, the text model is unloaded first. The Local models tab shows what is running and has **Free memory now**. ComfyUI is not stopped or emptied while it is making something, whether by the app or work queued in ComfyUI itself: this covers the idle timer, opening a story that does not use local pictures, and *Free memory now* (which says so). Closing or restarting the app still frees everything.

**Local-model mode** (same tab, off by default) helps small Ollama models: it folds older history into the memory summary sooner, steadies the writing and tidies unfinished replies (fitting requests to the Context size happens for every Ollama narrator, with or without it). It does not affect online AIs.

**Context size** (same tab) is automatic unless you fix it: the tab lists each installed model with the size measured for it. A model that Ollama leaves partly on the processor is moved onto the graphics card whole when it fits, which is much faster. On cards with less than 24 GB of video memory, text and local pictures **take turns**: ComfyUI starts with the first picture and may be closed again when the story model needs its memory.

**What the app repairs for local models.** A reply that starts to copy an earlier one is stopped and rewritten, and reused sentences are removed. The side panel, items and money follow every reply, and a purchase the narrator forgot to book is added once. Picture tags in the wrong brackets, bare status lines, half-written tags and copied headings are put right, and a closing paragraph that only lists your choices is left out. A failed Ollama request is tried once more, and the message says what to change if it fails again.

**What the app works out itself for local models.** With Local-model mode on, the app keeps the books by plain rules, without an extra AI call, and the model only writes the story: XP, levels, stats and points change only by what a reply announces; quests are read from the printed quest lines and paid once; the clock and the day follow your move ("I sleep until dawn") and the times a reply shows; hunger and thirst follow the clock when their tracker's note says which way they go; something you only see is not picked up, and a thing you never had is not found. You can spend points in your own words ("I put my points into Reflexes and Stamina"). Menu commands such as *Quests* or *Status* are answered at once (see *Command buttons*). Online narrators do these things themselves.

**💻 Local only** (the story header) plays one story with local models only: one Ollama model narrates and does every helper job, ComfyUI draws when it is set up, and Local-model mode is on; switching it off puts the story's earlier AI choices back. With Local-model mode on, an Ollama narrator gets a **layered prompt** built for small windows: the story prompt and rules, the knowledge base (lore entries), a ~200-character version of your character (Avatar → *Short version for local models*), the recent turns, then your move followed by *[Previous History]* (story so far, recent events of the characters in the scene, relationships, current goal and quests, the side panel), three long-term memories the local model picks for the moment, your notes in a `<system_note>` tag and the knowledge base entries the scene calls up (always-on entries sit near the top, which stays the same from move to move so the model does not reread the whole story prompt). Its window sets the model, the narration length (which, with the layered prompt, can go past a lower *Longest reply*), local pictures and the current goal; the Context size it shows is changed in ⚙ Settings → Local models. *Show what the narrator reads* in the Local only window shows the whole request. Settings → Local models → *Layered prompt* switches back to Classic and chooses how the long-term memories are picked.

### Backup and restore (everything)

**Settings → Backup & updates** backs up all stories, kept saves, pictures, videos, avatars, the character and species libraries, the usage log and settings (API keys left out unless you tick the box). **Download a backup** gives one complete .zip. You can also save backups into a backup folder, optionally automatically every N days: there each file is stored only once, so after the first backup only new or changed files take new space, and each backup can still restore everything. **Saved backups** lists them, with **Restore** and **Download .zip** for each. To move the backup folder's contents elsewhere, copy the **whole** folder (the small list files need the `storyteller-files` folder beside them). Because the backups share those files, a damaged disk can affect several at once, so keep a downloaded .zip on another drive. Restoring puts a backup's files back after saving a safety copy. This protects against a lost disk; the per-story backups (📝 Story → Memory → Backups) protect against bad edits.

### Phone and tablet

The layout adapts to small screens. To play from a phone or tablet on your home network, turn on **Settings → Phone & tablet** and restart: the tab shows the address to open on the phone and a 6-digit **PIN** (other devices enter it once; this computer never needs it). Only devices on your home network are let in, and the phone talks only to this computer. If your computer has a firewall (Ubuntu's `ufw`), allow your home network once, as shown in that tab. (`./run-lan.sh` still works for a one-off session.) A device that has entered the PIN is **remembered**, also after a restart (Settings → Phone & tablet lists them with a *Forget* button). On a phone the header folds into a slim row with a ☰ menu, and a small tab on the right edge (or a swipe from the edge) opens the status panel.

**Tested on a phone (version 1.6):** checked on a real Android phone over a home network and at phone width in a desktop browser: all 38 screens and dialogs open without sideways overflow or script errors, the phone loads nothing from the internet, and a phone cannot read the PIN, close the app or make a bug report. The screens have been reorganised since. For versions 1.11 and 1.12 the settings and story windows were checked again at phone width in a desktop browser (no sideways overflow or script errors), but the pass on a real phone has not been repeated. iPhone and iPad have not been tested.

---

## Settings reference

⚙ Settings is the window for the app-wide things, the same from the Home screen and from inside a story. What one story sets for itself is under **📝 Story → ⚙ Story settings** (see [Story settings](#story-settings)) and **🎙 Narration**, and every picture setting is under **🖼 Art**. Not sure where something is? Press **🔎 Find a setting** and type a word such as *font*, *dice* or *budget*.

| Tab | Contains |
|---|---|
| **AI models** | Which AI narrates, helps and (optionally) does the small jobs; Claude's thinking and effort; room for hidden thinking; the list of AI providers and their keys; the welcome guide. |
| **Story defaults** | Creativity and longest reply for stories that do not set their own; what new stories start with (side panel, art style); the avatar library on/off. |
| **Memory & cost** | Spending limit; **💲 Usage & cost**; when to summarize and how much to keep word for word; the key events log, character memory and its size; turn digests; Claude prompt caching, cache lifetime and keep-warm. |
| **Appearance** | Background and text colours (presets, live preview, contrast check); the story's text size and font; two-tone story text and how dim the narration is; backdrop on/off and strength (drawing, uploading and automatic changing are under 🖼 Art → Backgrounds). |
| **Phone & tablet** | Let devices on your home network open the app, with a PIN; optionally let them restart (never close) the app. |
| **Local models** | What is running now and *Free memory now*; Local-model mode; the context size, with each model's measured size; the layered prompt and long-term memories; loading and unloading Ollama models automatically. (Starting and stopping ComfyUI is under 🖼 Art → Picture makers.) |
| **Backup & updates** | Whole-app backups (download, automatic, restore), **Storage & deleted stories**, report a bug, update check. Exporting one story is 🧰 → 📤 Export. |

---

## Troubleshooting

**Report a bug.** *Settings → Backup & updates → Report a bug* builds **one .zip file** to attach to a problem report on GitHub (Issues), together with your own explanation. You choose the game that went wrong and describe what happened, and the app captures how far it got (counts, settings, side-panel state, the recent turns with the app's own data on them, memory, story beats, lore, cast), **the problems it can find by itself** (turns that do not alternate, memory covering more turns than exist, missing picture files, a story model whose service has no key, format slips in the last replies, services that do not answer, recent errors and failed requests, Python tracebacks in the log), the errors the page noticed, and your settings and hardware. **Personal data is removed before anything is written:** API keys and tokens, your PIN, e-mail addresses, phone numbers, links, IP addresses, file paths, your computer's user and host name and, by default, the player's and characters' names (they become *Player* and *Character A, B…*; untick to keep them). You can leave out the story text (prompt, memory and replies) for a private story, choose how many recent turns to include, and leave out the logs. **Before you download, you see what is in the file**: the problems found, what was removed (by kind) and a summary; the file is checked a last time for your keys, user name and home folder, and a file that cannot be made safe is replaced by a note. Pictures, your keys and the rest of your data folder are never included, and **the app never uploads anything**: you attach the file yourself.

| Problem | Try |
|---|---|
| The icon does nothing | Run `./launch.sh` (Windows: `launch.bat`) in a terminal and read the message; check `data/server.log`. The first-time setup (`.venv`) must be done. |
| "needs a key" / no models listed | Paste the API key in Settings → AI models, press **Save key** next to it, then *Re-scan*. Check the key belongs to that company. |
| A reply is cut off | A notice under the reply says so; press **Continue it** (or ⏩ under the reply). If it keeps happening, raise **Longest reply** (📝 Story → ⚙ Story settings → Writing, or ⚙ Settings → Story defaults for every story). With Claude, keep *Effort* on Low. Hidden thinking counts toward the limit, and some models (such as Claude Sonnet 5.5) can think even on *Lowest available*, so **Room for hidden thinking** (⚙ Settings → AI models) is added for story replies: a long reply may then run past Longest reply by up to that much (you pay only for what is used; 0 makes the limit strict). |
| Pictures don't appear next to dialogue | The narrator must write portrait tags. Make sure the story prompt's *Images* section tells it to (see Technical notes), and that the character has pictures in 🧰 → Cast. |
| The AI refused my move | The message under your move gives the service's own reason. Press **💻 Retry on this computer** or pick another model to send the same move there; the story keeps its narrator. A model that refuses often can be changed in the header's model menu, or play the story with **💻 Local only**. |
| Picture drawing fails | 🖼 Art → Picture makers → Test. For ComfyUI, check it is running (Settings → Local models shows this). |
| A local model is very slow | It doesn't fit in video memory. Choose a smaller model, set Context size to *Automatic* (⚙ Settings → Local models), or turn on *Make room for pictures* / use online pictures. |
| No graphics card is found, or local pictures suddenly fail | If the graphics driver was updated, restart the computer: until then the card may not work properly. The app says so in the AI chooser when it notices. |
| The narrator keeps repeating a wrong fact | 📝 Story → Memory: fix the summary and add a **pinned fact**. |
| The story contradicts itself (eye colour, who is alive, where someone is) | 📝 Story → Memory → **🔎 Continuity check**. |
| I changed something and want it back | 📝 Story → Memory → **Backups** (per story) or Settings → Backup & updates → **Restore** (everything). |
| Spending limit says unknown prices | 💲 Usage → Prices: add a row for the model. |

---

## Technical notes

*(For people who want to look under the hood. You do not need these to play.)*

**Browser safety.** The app only answers pages opened as `localhost` or `127.0.0.1`, and a request that changes something must come from the app's own page, so other websites open in your browser cannot use it (for example to press Quit or read your stories). Tools such as `curl` are unaffected.

**Where things are.** `app/` is the server (Python, FastAPI); `static/` is the browser app; `examples/` holds the example story package, a sample story prompt and a template; `workflows/` holds ComfyUI workflows; `data/` holds everything of yours (stories, pictures, avatars, settings, usage log, backups). Back up `data/` or use Settings → Backup & updates. API keys you enter are stored in `data/config.json` in plain text: keep that folder private and never share or commit it.

**How a turn is built.** Each request is laid out so its start never changes: story prompt, your avatar, the author's cast notes and endings, the picture rules and engine rules; then your notes, the prologue and the memory summary; then the history (append-only); and last, a note attached to your newest message with the live side-panel data, the list of pictures available now (moods and places), and the character memory of whoever is in the scene. This is what makes caching work: Claude marks cache breakpoints after the stable blocks and after the last reply (cached reads cost about 10% of normal; writes cost 25% more for the 5-minute lifetime, 100% more for 1 hour), Ollama reuses its own copy when the prompt start is identical, and other online services cache matching prefixes automatically. Changing the story prompt, cast notes, art options or content setting, or updating the memory summary, makes the next Claude turn rewrite the cache once (Settings → Memory & cost → 💲 Usage & cost → *Narrator cache* shows how often and why). New pictures do not: the list of moods and places rides on the newest message. **Keep warm** sends a 1-token request shortly before the cache would expire. The line under each reply shows cached versus new tokens.

**Portrait tags.** The narrator writes `[[Name/mood]]` (or the longer `![](portrait:Name/mood)`, both work) on its own line above each line of dialogue; the app shows the matching picture. The app adds a PORTRAITS section to the instructions listing the available names and moods (characters with identical moods share one line). A story prompt that works well says, in its *Images* section: put the tag directly above every NPC dialogue line, spelled exactly as listed, mood lowercase with its number, and show it in the dialogue-format example.

**Status panels.** If the story prompt makes the narrator print a status panel (a fenced `Info` block with a `Characters──` section of rows like `Name:👤/❤️95(+1)/Location/"thought"`), the side panel can read it. Otherwise the state block or the AI fills the panel.

**ComfyUI on Windows.** For *Start and stop ComfyUI automatically*, set *How to start ComfyUI* to a `.bat` file that starts it (the portable ComfyUI download includes `run_nvidia_gpu.bat`; a path with spaces needs quotes). The default on Windows is `ComfyUI\start.bat` in your user folder.

**ComfyUI (local pictures).** Install ComfyUI from github.com/comfyanonymous/ComfyUI, put an SDXL-class checkpoint in `models/checkpoints`, start it (it should listen on `127.0.0.1:8188`), and select it under 🖼 Art → Picture makers. The built-in starter workflow is plain text-to-image. For consistent faces the project includes `workflows/comfyui-ipadapter-face.json`, a workflow with an IPAdapter face node that takes up to three reference pictures; it needs the IPAdapter custom node and its models installed in ComfyUI. Workflows use placeholders: `{{prompt}} {{negative}} {{seed}} {{width}} {{height}} {{model}}` and `{{ref1}}…{{ref3}}` for reference pictures. Anime SDXL models follow short tag-style prompts best, so each picture service has a *Prompt style* (Tags or Sentences). Scene descriptions are kept safe for work. Diffusion models in `models/diffusion_models` (FLUX.2 klein, Chroma, Qwen-Image, Anima, Krea 2) are recognised by what they are, whatever they are called, and drawn with the built-in workflow for their kind, with the text encoder and VAE files you actually have filled in. Krea 2 Turbo uses its few-step settings with no negative prompt, and so does Z-Image Turbo (8 steps, sentence prompts, no reference pictures). If the InsightFace face detector is installed in ComfyUI, an adult picture drawn with reference pictures that comes out with two faces is drawn again (up to twice).

**Automatic image rules.** Every turn the app adds a short *Images in this app* note, so prompts written for other sites (image keywords, outside picture links) can't make the narrator print pictures that can't be shown. You don't edit your prompt for this. **New-character art (opt-in).** In 🖼 Art → Style & options, tick *Let the narrator flag new named characters*: the narrator then ends a reply with a hidden `<newchar>Name | looks</newchar>` tag when someone new appears, the character joins the cast with that description, and the 🎨 banner offers to draw them. Once they have pictures, portrait tags are used automatically. It's off by default.

**Picture services.** 🖼 Art → *Picture makers* (also 🖼 Picture makers on the Home screen) shows one collapsed card each for Gemini, Grok (xAI), OpenAI and Local (ComfyUI), with a short status (key saved, running…). Open one only when you need its settings. Its model box lists what that service really offers and is the same choice as the picture line of the AI chooser: change either and the other follows. The **Art style** dropdown (🖼 Art → Style & options; the defaults for new stories are in Settings → AI models on the Home screen) lists styles that suit your detected local checkpoint(s) and any online service with a key; it sets the open story's art style and is the starting style for new stories.

**Picture types and art style.** Picture types (moods such as `smile` or `combat`) are grouped into **Image categories**, which you can rename, reorder, add to and delete (🗂 *Image categories…*). Each type has editable wording for what is drawn, can be in the **Basic** or **Extended** set drawn for a new character, and can be reworded for one story only. To edit those two lists as a whole, one picture type per line, open **📋 Draw sets** (in 🖼 Art → Picture makers, or inside Image categories). The narrator is told to use a character's existing pictures before asking for a new one. **Art style:** every picture follows the story's *art direction*. Pick a ready-made style (anime, light-novel, manga, semi-realistic, realistic, comic, watercolor, painterly, chibi) or write your own: in the creator's trackers/art section, 🖼 Art → Style & options, or at the top of the *Art for new characters* window, which asks for one when a story has none. When a character already has pictures, new pictures are told to match the style of those pictures first.

**More expressions.** 40 more built-in expressions (laugh, grin, cry, sob, awe, contempt, flustered, shame-rage, yawn, asleep, panic, tease, kiss, fake smile and more) are part of the **Expressions** image category. Draw them with *All: Expressions* in a character's Images tab or in the "also draw" choice when you pick a face. A wedding dress is an outfit idea now: in a character's Outfits panel (turn on Outfits in Art → Style & options), press *＋ wedding dress*.

**Action moods.** Two more sets of picture types sit next to Basic and Extended: an **Action set** (combat, strike, guard, dodge, charge, leap, aim, cast, draw weapon, wounded, knocked down, defeated, exhausted, flee, sneak, battle cry, victory, dead) and, **only in stories with Adult content on**, an **Adult action set** of its own (aroused, seductive, undressing, lingerie, showering, bathing, nude, climaxing, afterglow). Draw either from a character's page (*Draw the set*) or right after choosing a face; the adult one is hidden, refused and left out of the narrator's instructions unless the story's adult switch is on, and its pictures are drawn by the adult picture maker when one is set up. Action pictures are drawn as a three-quarter shot with the face and upper body as the focus, shown cropped to the upper body in the story, and open whole when clicked, like combat and dead. With **Art → Style & options → Action moods** (on by default; untick to turn it off) the narrator is told to prefer these over calm expressions in fights, chases and danger (and, in adult stories, intimate scenes), and gets a reminder each turn while the last exchange was action.

**Portrait packs.** 🧰 → Cast → *Import portraits…* reads a folder with one sub-folder per character and pictures named for moods (`Mara/Angry 1.webp`). It shows a preview first, copies (never moves) files, and skips pictures already imported. Folders named like `Sub-NPCS` or `Extras` become one-picture characters; folders like `Intro` or `Gallery` are skipped.

**Optional, halve the memory a local model's context uses** (run once):

```bash
sudo systemctl edit ollama   # add under [Service]: Environment="OLLAMA_FLASH_ATTENTION=1" and Environment="OLLAMA_KV_CACHE_TYPE=q8_0"
sudo systemctl restart ollama
```

**Adding another AI service.** Anything with an OpenAI-compatible API (OpenRouter, LM Studio, DeepSeek…) can be added under Settings → AI models → Providers. Provider code lives in `app/providers.py`.

**Self-test.** `tests/run-tests.sh` (Windows: `tests\run-tests.bat`) checks that saving, story turns, pictures and the picture bin, backups, the world clock and the story warnings still work, and that every address the pages call exists on the server. It works in a temporary data folder with a pretend AI and picture maker, so your stories and settings are not touched and nothing is sent anywhere. Add `-v` to see every check. It does not check how the screens look.

## License and privacy

Released under the MIT License (see `LICENSE`). The app has no accounts and sends no usage data anywhere. Text is sent only to the AI service you choose (and picture prompts to the picture service you choose); with local models nothing leaves your computer.
