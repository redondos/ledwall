---
name: LEDWall
description: The web UI that decides what two HUB75 LED panels on a wall show. Departure Board skin, day and night hall.
colors:
  hall: "#ECEBE6"
  enamel: "#FAFAF7"
  enamel-shade: "#E2E0D9"
  board-black: "#141414"
  flap-tile: "#2A2A2A"
  flap-white: "#F4F1E8"
  board-grey: "#ADA99E"
  signal-yellow: "#F6C343"
  signal-green: "#2F6B4F"
  signal-red: "#B8352A"
  amber-ink: "#8A5A00"
  ink: "#141414"
  ink-2: "#4A4842"
  ink-3: "#66635C"
  night-hall: "#161718"
  night-enamel: "#202123"
  night-enamel-shade: "#2A2B2E"
  night-board: "#0C0C0C"
  night-ink: "#F2F0E8"
  night-ink-2: "#BDBAB0"
  night-ink-3: "#96938A"
  night-green: "#5DBB8A"
  night-red: "#EE6A5B"
typography:
  display:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "36px"
    fontWeight: 800
    lineHeight: 1.02
    letterSpacing: "0em"
    fontVariation: "\"wdth\" 72"
  flap:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "clamp(21px, 6vw, 30px)"
    fontWeight: 800
    lineHeight: 1
    fontVariation: "\"wdth\" 72"
  title:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "19px"
    fontWeight: 800
    lineHeight: 1.1
    letterSpacing: "0.02em"
    fontVariation: "\"wdth\" 72"
  body:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "15px"
    fontWeight: 400
    lineHeight: 1.45
    fontFeature: "\"tnum\""
  row:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "16px"
    fontWeight: 700
    lineHeight: 1.2
  label:
    fontFamily: "\"Archivo LW\", \"Helvetica Neue\", Helvetica, Arial, system-ui, sans-serif"
    fontSize: "11px"
    fontWeight: 700
    lineHeight: 1.3
    letterSpacing: "0.12em"
    fontVariation: "\"wdth\" 72"
rounded:
  tile: "3px"
  key: "4px"
  row: "6px"
  card: "8px"
  sheet: "10px"
spacing:
  xs: "6px"
  sm: "10px"
  md: "14px"
  lg: "18px"
  xl: "32px"
components:
  key-primary:
    backgroundColor: "{colors.board-black}"
    textColor: "{colors.enamel}"
    typography: "{typography.label}"
    rounded: "{rounded.key}"
    padding: "0 16px"
    height: "36px"
  key:
    backgroundColor: "{colors.enamel}"
    textColor: "{colors.ink}"
    typography: "{typography.label}"
    rounded: "{rounded.key}"
    padding: "0 16px"
    height: "36px"
  play-button:
    backgroundColor: "{colors.board-black}"
    textColor: "{colors.enamel}"
    rounded: "{rounded.key}"
    padding: "0 12px"
    height: "34px"
  stamp-now-showing:
    backgroundColor: "{colors.signal-green}"
    textColor: "#FFFFFF"
    typography: "{typography.label}"
    rounded: "{rounded.tile}"
    height: "24px"
  stamp-offline:
    backgroundColor: "{colors.signal-red}"
    textColor: "#FFFFFF"
    typography: "{typography.label}"
    rounded: "{rounded.tile}"
    height: "24px"
  flap:
    backgroundColor: "{colors.flap-tile}"
    textColor: "{colors.flap-white}"
    typography: "{typography.flap}"
    rounded: "{rounded.tile}"
  platform:
    backgroundColor: "{colors.board-black}"
    textColor: "{colors.flap-white}"
    rounded: "{rounded.card}"
    padding: "12px"
  sign-bar:
    backgroundColor: "{colors.signal-yellow}"
    textColor: "{colors.ink}"
    height: "58px"
  tab-bar:
    backgroundColor: "{colors.board-black}"
    textColor: "{colors.board-grey}"
    height: "60px"
  timetable-code:
    backgroundColor: "{colors.board-black}"
    textColor: "{colors.flap-white}"
    rounded: "{rounded.tile}"
    height: "24px"
---

# Design System: LEDWall

## Overview

**Creative North Star: "The Departure Board"**

Each panel is a platform on a station departure board: what is showing, what plays next, and a status that flips only when the board itself confirms it. The hall is light enamel by day and dark by night; the board, the rail, the tab bar and the flap tiles are always board black; signal yellow marks signs and the place you are; signal green says NOW SHOWING, signal red says OFFLINE or CANCELLED. Everything is squared, ruled with hairlines, and set in one grotesk, Archivo, condensed to caps for signage.

The structure is pick a panel, then three tabs: **Play** (the platform and a timetable of what plays instantly), **Scenes** (playlists to play), **Manage** (Slots, Install, Scenes editing, Schedule, Board). Play and Scenes are the guest path and never write flash; Manage holds every owner tool. Phones get a yellow sign bar with the LEDWall wordmark and the panel switch, and a black tab bar; from 1024 px a board-black rail lists the panels and their tabs, with the platform left and the timetable right.

The page stays offline: Archivo is embedded as a Latin subset (SIL Open Font License 1.1), and nothing loads from another host.

**Key Characteristics:**
- One platform per panel: live picture, flap title, stamp row, controls and brightness on one board-black block.
- The flap title flips only when the board's report of what it shows changes; never on a tap, never under reduced motion.
- State words come from the board: NOW SHOWING, PAUSED, NOTHING REPORTED, OFFLINE, NEVER SEEN; a refused action stays on the page stamped CANCELLED.
- One code per show on every screen: slot numbers 01-12, F1, F2 for effects, LP for the server's loop.
- Unknown values read "not reported", never zero.

## Colors

Restrained in the hall, committed on the board: light enamel neutrals around board black, with three signal colours that each mean one thing.

### Primary
- **Board Black** (board-black): the platform, the rail, the tab bar, the docked now-bar, flap tiles' frame, timetable codes, and the primary key by day.
- **Signal Yellow** (signal-yellow): the phone sign bar, the rail's brand plate, the active tab and rail row, the playing slot's outline, the current timetable code, the primary key at night, focus rings on board surfaces.

### Status
- **Signal Green** (signal-green; night-green at night): NOW SHOWING, the ON button on the playing row, live streams.
- **Signal Red** (signal-red; night-red at night): OFFLINE, NEVER SEEN, the CANCELLED stamp, destructive confirmations.
- **Amber Ink** (amber-ink): caution text by day (needs a flash write, replace-a-slot prices); the hatching uses it too.

### Neutral
- **Hall / Enamel / Enamel Shade** (hall, enamel, enamel-shade): ground, cards and fields, secondary fills.
- **Ink, Ink 2, Ink 3** (ink, ink-2, ink-3): three text levels; Ink 3 holds 5:1 on the hall.
- **Flap White / Board Grey** (flap-white, board-grey): text on board black.
- **Night Hall set** (night-hall, night-enamel, night-enamel-shade, night-board, night-ink, night-ink-2, night-ink-3): the same roles at night.

### Named Rules
**The Report Rule.** Green means the board itself reported it. Nothing turns green on intent: a sent request stays neutral until the board's own report confirms it.

**The Hatch Rule.** Anything that needs a flash write before it can play is drawn with 135-degree amber hatching; on guest pages it reads "passed over here".

**The True Black Rule.** A panel picture sits on black, pixelated, at the panel's own aspect ratio, with only the LED dot mask over it.

## Typography

**Display, body and labels:** Archivo (embedded "Archivo LW", weights 400-800, width 62-100%), falling back to Helvetica Neue and the system sans.

**Character:** a transit grotesk. Condensed caps (width 72-80%) carry every sign, label, key and tab; normal width carries reading text and row names.

### Hierarchy
- **Display** (800, 36px, width 72%, caps): page titles (PICK A PANEL, SCENES, SLOTS).
- **Flap** (800, 21-30px, width 72%, caps on tiles 0.86em wide): the platform's title, one tile per letter, a hairline across the middle.
- **Title** (800, 19px, width 72%, caps): shelf heads (PLAYS NOW), panel names, sheet titles.
- **Row** (700, 16px): timetable and list names.
- **Body** (400, 15px, 1.45, tabular numerals): explanations and hints.
- **Label** (700, 11px, 0.12em, width 72%, caps): table headers, rail groups, stamp text, keys at 12.5-13px.

### Named Rules
**The Signage Rule.** Caps are condensed and tracked; reading text is never set in caps.

## Layout

Phone first. One column with 18px gutters; the platform spans the column, its square picture held to about half the width so the stamp, the controls and two timetable rows fit above the tab bar at 390x844. The now-bar docks full width above the tab bar on board pages other than Play. Manage pages open with a row of square sub-tabs.

From 1024px: a 272px board-black rail (brand plate, Home, panels grouped by model with their three tabs, Manage's pages nested under it, hall lighting at the foot); the view widens to 1120px; Play becomes two top-aligned columns, the platform (480px, 600px for the wide panel) and the timetable; sheets become centred dialogs.

Spacing steps: 6, 10, 14, 18 and 32px.

## Elevation & Depth

Flat. Surfaces separate by colour and 1px hairlines, not shadows. The only shadow is under floating sheets and the toast (`0 18px 40px -20px rgba(20,20,20,.45)`, deeper at night). No glass, no blur, no glow.

## Shapes

Squared enamel: 3px tiles and codes, 4px keys and chips, 6px rows and the docked bar's inner parts, 8px cards and the platform, 10px sheets. No pills.

## Components

### Keys
- **Primary:** board black with enamel text by day, signal yellow with black text at night; condensed caps.
- **Secondary:** enamel with a 1.5px ink ring; on the platform, transparent with a board-grey ring.
- **Play (timetable):** board black, condensed caps, a drawn play icon; the playing row's key turns signal green and reads ON.

### Stamps
- **NOW SHOWING / PAUSED / NOTHING REPORTED / OFFLINE / NEVER SEEN:** 24px condensed caps on a signal fill (outline for NOTHING REPORTED), followed on the same row by the evidence: when the board last reported, and the next change.
- **CANCELLED:** a red-ringed stamp before a refused action's message, which stays on the page.

### Platform (signature)
The board-black block on Play: the size word and panel name in yellow, the live picture, the flap title, the stamp row, then Tune / Black / Turn off and brightness. Inside it the tokens are remapped (accent becomes signal yellow, ink becomes flap white) so every control reads on black.

### Timetable (signature)
PLAYS NOW: a ruled header (No, Show, Length), rows of code tile, name, length and PLAY. Only what plays without a flash write appears here.

### Navigation
- **Phone:** yellow sign bar (wordmark, panel switch), black tab bar PLAY / SCENES / MANAGE with a 3px yellow top edge on the active tab.
- **Desktop:** the board-black rail; the active row is a yellow plate.

### Inputs
Search and fields: enamel, 6px, hairline ring; placeholders in Ink 3. Range sliders use the accent (yellow on the platform).

## Do's and Don'ts

### Do:
- **Do** keep every flash-writing or owner action in Manage; Play and Scenes never write.
- **Do** flip the flap title only on the board's own change of report, and show it still under reduced motion.
- **Do** write "not reported" when the board has not said; never print a zero for an unknown.
- **Do** give each show one code and use it on every screen.
- **Do** keep the page offline: embedded faces, same-origin assets only.

### Don't:
- **Don't** use green for anything the board has not confirmed.
- **Don't** reintroduce pills, glass, blur, glow or gradient fills; the hall is flat enamel.
- **Don't** put owner vocabulary (slots, KB, wear, installs) on Play, Scenes or Home.
- **Don't** set an eyebrow label above a heading; context goes under the title.
