# VaalBattles

VaalBattles is a free, open-source battle placement solver and companion overlay for Path of Exile 2's **Conquerors of Wraeclast** league mechanic, built as a sister app to [VaalAuras](https://github.com/MayuzumiSayaka/VaalAuras). When you press the scan hotkey on the Battlefield screen, it reads the enemy formation and your available troops to show the best 2×4 placement for your army. All gameplay inputs are performed by the player — VaalBattles sends no keystrokes, mouse clicks, or gameplay commands to the game, and does not read game memory or modify the game client. VaalBattles is not affiliated with or endorsed by Grinding Gear Games.

[![Discord](https://img.shields.io/badge/Discord-Join-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/GQVy8uUBW)
[![Twitch](https://img.shields.io/badge/Twitch-Follow-9146FF?style=for-the-badge&logo=twitch&logoColor=white)](https://twitch.tv/icddsayaka)
[![Patreon](https://img.shields.io/badge/Patreon-Support-F96854?style=for-the-badge&logo=patreon&logoColor=white)](https://patreon.com/SayakaNyokota)

## Features

- **Reserves & Full-Screen Atlas Map Planner (`F7`):** Open your Reserves tab and press `F7` once (works cleanly even when your Inventory panel is open!) so VaalBattles learns your full Active Army and Reserve Troops (including Veteran and Elite ranks). Then click any map node anywhere on the Atlas and press `F7` — VaalBattles finds the enemy popup anywhere on screen while ignoring open Inventory panels, checks Required Power and Siege Weapon requirements, and highlights recommended Reserve cards with a green rotating glow (`TAKE → slot`) and non-optimal Active Army cards with a reverse-rotating red glow (`SWAP OUT`). As you swap units, VaalBattles detects every swap live and updates completed slots to green `✓ CORRECT`.
- **Siege Weapon (7+1) & Gate Lane Detection:** Detects `Required: Siege Weapon` on Atlas map popups and the dedicated Siege Weapon slot (Catapult / Trebuchet) on the Battlefield, automatically locates the **`CHECKPOINT`** gate label to lock the Catapult to the exact Backline lane facing the gate (`B1–B4`), lets you press **`1`–`4`** anytime during Battlefield setup (`1` = `B1`, `2` = `B2`, `3` = `B3`, `4` = `B4`) to remap the Catapult on the fly, places a surviving defender right in front of it, and optimizes your best 7 deployed squads.
- **Built-In How to Use Guide:** Click **How to Use** in the app header anytime for a quick 4-step walkthrough of the Reserves → Atlas Map → Glowing Reserves → Battlefield workflow.
- **Instant Multi-Biome Battlefield Scanning (`F7`):** Reads enemy squads across every battlefield arena, your bottom-left Roster (`I` & `II`), 1- to 5-digit troop counts, and total Army Power — including inferring hidden Enemy Back 1 units covered by the `BATTLEFIELD` banner.
- **Full Conquerors of Wraeclast Troop Mechanics:** Includes all 77 troops, Veteran (+50%) and Elite (+100%) rank scaling, and every positional interaction — Adjacent Fire/Lightning empowerment, Endurance, Armour Breaking, Close & Distant Daze, Aligned Inspired & Siphoning Shot, Front Invigorated & Intangible, Unleashed isolation, Vampiric scaling, Ranged Block, Unholy Magic immunity, Backline targeting, Thrown Melee, and Undying / Consumable rules.
- **Optimize for Your Goal, Focus Target & Modifier Simulations:** Defaults to **Minimize Losses** (win while preserving the most Army Power and Gold value), with quick toggles for **Max Win Margin**, **Allow Benching**, and a **Simulations slider (`10,000` – `1,000,000`)** that stress-tests top placements against randomized Magic (blue) and Rare (yellow) enemy modifiers to show Win Chance %, expected loss ranges, and a crimson **`⌖ FOCUS FIRST`** crosshair marking the single enemy squad most likely to kill your troops.
- **Dynamic Live In-Battle Win % Tracker:** Once a fight starts, VaalBattles automatically replaces pre-battle placement circles with a compact live Win Probability gauge that scans remaining Player vs Enemy troops/power and updates your Win Chance % in real time as either army depletes.
- **Visual Click-Through Overlay (`F8`):** Highlights recommended Reserve cards in bright green, summarizes Atlas Map loadouts beside the map popup, and tags every Battlefield Roster card (`→ F1..B4`) with color-coded target portraits, buff synergy lines, counter callouts, and estimated casualties. Auto-hides when you alt-tab out of Path of Exile 2.
- **Interactive Battle Planner (`F9`):** Click any Enemy or Roster slot inside the app window to edit counts, swap troops, compare your current layout against the recommended layout, or load a screenshot file.
- **5 VaalAuras Themes:** Switch live between **Vaal**, **Divinity**, **Abyssal**, **Kalguuran**, and **Modern** — complete with the animated Vaal eye emblem and system tray controls.

## Hotkeys (Rebindable)

Click **Keybinds** in the top bar to rebind any shortcut below. VaalBattles automatically blocks keys Path of Exile 2 normally uses (movement, skills, flasks on global keys, UI panels, minimap, chat, etc.) so your game controls are never disrupted.

- **`F7`** — Scan whichever screen is open (Reserves tab, Atlas Map node preview, or Battlefield)
- **`1`–`4`** — During Battlefield setup, map the Catapult / Siege Weapon to Backline `B1`, `B2`, `B3`, or `B4` and instantly re-solve
- **`F8`** — Toggle the click-through overlay on or off
- **`F9`** — Bring the VaalBattles window to the front

## Download and Install

Get the installer for your platform from the [latest release](https://github.com/MayuzumiSayaka/VaalBattles/releases/latest).

### Windows (64-bit)

1. Download `VaalBattlesSetup.exe`.
2. Run the installer and follow the prompts. If you already have **VaalAuras** installed with a matching engine (CUDA, ROCm, DirectML, or CPU), VaalBattles automatically shares its Python 3.12, GPU libraries, and OCR models with zero extra gigabyte downloads.
3. Open **VaalBattles** from the Start menu or Desktop shortcut.

### Linux (x86-64)

1. Download `VaalBattlesSetup-linux-x86_64.sh`.
2. Open a terminal in your download folder and run:

   ```bash
   bash ./VaalBattlesSetup-linux-x86_64.sh
   ```

3. Follow the installer prompts, then open **VaalBattles** from your application menu.

## License

VaalBattles is licensed under the [GNU General Public License v3.0](LICENSE) (GPL-3.0-or-later).

## Disclaimer

VaalBattles is an unofficial, independent fan project. Grinding Gear Games Limited owns the rights to the Path of Exile 2 name and game icons used by VaalBattles. Troop data and portraits were sourced from [PoE2DB](https://poe2db.tw/Conquerors_of_Wraeclast_league#Troops).
