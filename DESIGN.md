---
name: CFS Sync
description: A graphite control panel for comparing physical filament slots with inventory.
colors:
  accent: "#2865dc"
  accent-2: "#3978ed"
  accent-line: "#58a9fc"
  accent-bg: "#182946"
  bg: "#0c0f14"
  surface-1: "#141921"
  surface-2: "#1a202a"
  surface-3: "#252e3a"
  line: "#35404f"
  line-strong: "#566171"
  text: "#f2f4f8"
  text-dim: "#c3cbd7"
  text-mute: "#a2adbc"
  ok: "#cbd8e8"
  info: "#7cc8f2"
  warn: "#F59E0B"
  bad: "#F87171"
  light-accent: "#225cc7"
  light-accent-2: "#164bac"
  light-accent-line: "#3478df"
  light-accent-bg: "#e5efff"
  light-bg: "#edf1f6"
  light-surface-1: "#fff"
  light-surface-2: "#f5f7fa"
  light-surface-3: "#e4eaf2"
  light-line: "#c8d1dd"
  light-line-strong: "#9baaba"
  light-text: "#172333"
  light-text-dim: "#3b4e64"
  light-text-mute: "#53667b"
  light-ok: "#38526e"
  light-info: "#1c5bb8"
  light-warn: "#B45309"
  light-bad: "#DC2626"
  white: "#fff"
typography:
  detail:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "32px"
    fontWeight: 800
    lineHeight: 1.45
  headline:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "26px"
    fontWeight: 700
    lineHeight: 1.45
  bay:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "24px"
    fontWeight: 800
    lineHeight: 1
  title:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "16px"
    fontWeight: 700
    lineHeight: 1.45
  body:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "14px"
    fontWeight: 400
    lineHeight: 1.45
  button:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "13px"
    fontWeight: 700
  label:
    fontFamily: "'Inter', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif"
    fontSize: "12px"
    fontWeight: 700
    lineHeight: 1.45
  reading:
    fontFamily: "'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
    fontSize: "12px"
    fontWeight: 600
    lineHeight: 1.45
rounded:
  swatch: "4px"
  badge: "6px"
  mini: "8px"
  nav: "9px"
  control: "10px"
  bay: "12px"
  panel: "16px"
spacing:
  xs: "4px"
  sm: "8px"
  md: "12px"
  lg: "16px"
  xl: "24px"
  gutter: "32px"
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.white}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
    typography: "{typography.button}"
  button-primary-hover:
    backgroundColor: "{colors.accent-2}"
  button-secondary:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
    typography: "{typography.button}"
  button-ghost:
    textColor: "{colors.text-dim}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
    typography: "{typography.button}"
  button-danger:
    textColor: "{colors.bad}"
    rounded: "{rounded.control}"
    padding: "9px 14px"
    typography: "{typography.button}"
  field:
    backgroundColor: "{colors.surface-2}"
    textColor: "{colors.text}"
    rounded: "{rounded.control}"
    padding: "10px 12px"
  navigation-selected:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.white}"
    rounded: "{rounded.nav}"
    padding: "9px 18px"
  difference:
    textColor: "{colors.warn}"
    rounded: "{rounded.badge}"
    padding: "3px 8px"
    typography: "{typography.label}"
  bay:
    backgroundColor: "{colors.surface-1}"
    textColor: "{colors.text}"
    rounded: "{rounded.bay}"
    padding: "16px"
    typography: "{typography.body}"
  bay-selected:
    backgroundColor: "{colors.accent-bg}"
    textColor: "{colors.text}"
    rounded: "{rounded.bay}"
    padding: "14px"
    typography: "{typography.body}"
---

# Design System: CFS Sync

## Overview

**Creative North Star: "The Printer Control Panel"**

The owner can look from a physical feeder to the screen and find the same slot by position and ID. Large wound reels show filament color. Aligned rows underneath give the owner material, spool ID and remaining weight in a consistent order.

Graphite keeps the reels distinct in low light. Blue shows where the owner is working. A difference stays visible in amber even when the owner selects that slot.

**Key Characteristics:**
- Physical slot order and repeated IDs
- Neutral surfaces with blue selection outlines
- Source labels beside color swatches
- Explicit results for incomplete comparisons

## Colors

### Primary

Control blue fills primary actions and the current navigation item. The selected bay uses a brighter blue edge and a tinted interior. A lighter information blue marks the active print slot.

**The Filament Color Rule.** Use inventory color for a mapped reel and reported color for an unmapped, present reel. Keep comparison results separate from the reel color.

### Secondary

Amber signals a difference, a warning or a remaining weight of 150 g or less. Red marks failures and destructive controls. Confirmed matches use a quiet check and text. Healthy connection indicators use cool gray.

### Neutral

Graphite sits behind three progressively lighter surfaces for panels, fields and hover states. Fine slate rules separate facts. Stronger edges surround bays and swatches. The light theme substitutes pale gray, white and dark ink while retaining the same roles.

## Typography

Inter leads the UI stack with system sans fallbacks. JetBrains Mono leads the monospace stack for connection values, form entries and audit measurements. Neither family requires a font download.

The selected ID (32px) and bay IDs (24px desktop, 20px phone) use extra bold weight. The overview heading (26px) and dialog titles (16px) use bold. Body text (14px) sits above buttons (13px) and comparison badges (12px) in size.

**The Alignment Rule.** Align each bay value to the right of its label and use bold weight for the value. Keep the unit with the measurement.

## Layout

Desktop content uses the full width with side gutters (32px). Four equal bays share a row with gaps (12px). The shared comparison places the ID, sources, facts and actions in four columns separated by 24px.

At 900px and below, actions move to their own row. At 820px the connection strip moves below the brand. At 720px the gutters shrink to 14px, bays form two columns and comparison sections stack. At 360px bay padding drops to 8px. A separate container query stacks the badge below the facts when the bay content is at most 270px wide.

## Elevation & Depth

Bays and comparisons rely on borders and surface tone. Supporting panels use a soft shadow. Dialogs and the settings drawer cast a deeper shadow over a dimmed, blurred backdrop. The sticky header uses a translucent surface with blur.

## Shapes

Round corners increase from source swatches through badges and controls to bays and dialogs. Connection indicators use pill shapes. A reel has six spokes, concentric windings and a dark central hub. Empty slots use a plain outline. A dashed outline signals unavailable color when the slot is not known to be empty.

## Components

### Buttons

Primary buttons use white text on blue. Secondary buttons use a bordered field surface. Ghost and danger buttons start transparent and gain a surface tint on hover. Pressing moves the button down 1px. Disabled buttons fade to 45% opacity. The printer preview spans the action group with a minimum height of 44px.

### Comparison badges

Use a check for a match and an outlined triangle for a difference. Name the difference in words. Unavailable results carry a text label without a verdict icon.

### Slot bays

The entire bay is a button. Hover changes the border color. Selection increases the border from 1px to 3px and reduces padding by 2px to keep the contents still. The selected ID repeats beside both sources in the shared comparison.

### Fields

Use a recessed surface, fine border and monospace entry text. Focus turns the border blue. Keyboard focus adds a two-tone ring.

### Navigation

Pair stroke icons with persistent text labels. The current page has a solid blue fill. Navigation and bay buttons add an offset outline for keyboard focus. Settings opens a drawer from the right.

## Do's and Don'ts

### Do
- Do preserve physical order when wrapping bays onto multiple rows.
- Do show the printer report and inventory assignment with separate labels and swatches.
- Do distinguish a preview from a confirmed printer write.

### Don't
- Don't infer a match from missing material or color data.
- Don't use selection to indicate which slot is printing.
- Don't hide a mapping when the printer reports an empty slot.
