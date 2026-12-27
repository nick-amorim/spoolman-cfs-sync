# CFS Sync layout proposals

**Design decision** · Desktop first, with occasional phone use. Each proposal uses the same example. Slot 1B is mapped to yellow PLA spool #6. The printer reports black PLA. Both readings could be accurate records of different things. Only the owner can confirm which spool is physically loaded.

## Selected direction · C, Box overview

Keep four bays in physical order with a shared detail panel below. On phones use two columns. Show the selected slot ID beside its details and keep print history reachable. The owner selected this layout and requested a replacement for the green palette.

The approved revision uses graphite surfaces, blue selection and primary actions, amber warnings and neutral checks. Preserve actual filament colors, including green. Label the two sources Spoolman and Printer. Treat all sample weights and print records as illustrative.

## A · Slot inspector

| Box 1 | Selected slot 1B | Available action |
|---|---|---|
| 1A · Match | Assigned spool #6 · Yellow PLA | Change spool |
| **1B · Color differs** | Printer · Generic PLA · Black | Review printer values |
| 1C · Match | Remaining weight from Spoolman | View spool |
| 1D · Empty | Usage and configuration history | Show history |

The list on the left stays in physical order. Choosing a slot replaces the entire right pane. On a phone, the record opens as a separate view and Back returns to the same scroll position. This works best for repeated edits to one slot. Comparing several loaded spools takes more navigation.

## B · Slot comparison

| Box 1 | Spoolman | Printer | Status | Next action |
|---|---|---|---|---|
| 1A | #15 · Black PETG | Black PETG | Match | Details |
| **1B** | **#6 · Yellow PLA** | **Black PLA** | **Color differs** | **Review** |
| 1C | #22 · White PLA | White PLA | Match | Details |
| 1D | Unassigned | Empty | Empty | Assign spool |

Each row has a stable position. Put color samples beside their names and align the remaining grams at the right. Expand Review beneath 1B without moving the other rows out of context. On a phone, stack the two sources beneath each slot ID. Keep named differences visible while the details are collapsed. The main risk is crowding with long vendor and material names.

## C · Box overview

| 1A | 1B | 1C | 1D |
|---|---|---|---|
| Black PETG | Yellow PLA | White PLA | Empty |
| #15 · Match | **#6 · Color differs** | #22 · Match | Unassigned |

Select a bay to reveal a shared detail area below. A running print marks the active bay without reordering it. On phones use two columns and keep the selected slot in the detail heading. This works best when standing at the printer. Multiple boxes and long names cost more space.

## The same three tasks in every layout

1. **Before printing** — Show “1B · Color differs” with the two sources together. Ask “Which spool is loaded?” If the inventory assignment is wrong, offer Change spool. If the printer data is wrong, offer Preview printer change. Saving a preferred profile stays separate. Show exactly which fields change, including temperatures and pressure advance when different. Only offer Apply after a valid preview, then show verified readback or an explicit uncertain outcome.
2. **During printing** — Keep slot positions fixed. Show job name, active slot and spool ID, tracked length per used slot and sync state. In post-print mode say “Will sync after print”. Distinguish “Active slot unknown” from idle. Explain why printer edits are locked. Refresh data without stealing focus or closing the user's work.
3. **After printing** — Show the last print's inventory result. Open the audit for expected versus observed length by spool, automatic corrections, remaining discrepancies and report export. Offer a correction only when the server confirms eligibility. If a request may already have taken effect, show “Check Spoolman before retrying” and preserve the evidence.

## What should improve

- Replace the duplicate idle slot strip and grid with a single working view. Show connection failures and data age near affected values. Keep polling controls in Settings.
- Reduce four competing actions per mapped slot to one relevant action. Keep Unmap and local weight controls available in slot details, clearly separated from printer configuration.
- Preserve light and dark themes, keyboard navigation, visible focus, and readable status text without relying on color. Keep safety and permission checks on the server.
- Validate with one and four boxes, no active print, slow or missing data, a matching slot, an empty slot, a mismatch, a paused print, expired preview, uncertain confirmation and a completed multicolor print.
