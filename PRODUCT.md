# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

A solo 3D printer owner who works primarily on desktop and occasionally checks or changes a slot from a phone.

## Product Purpose

Help the owner decide, in priority order, whether the loaded filaments match their intended assignments, whether a running print is using the right spools, and whether completed prints deducted the right amounts.

## Positioning

spoolman-cfs-sync connects a Creality CFS slot to a specific Spoolman spool. It attributes extrusion across tool changes using executed G-code and checks the inventory outcome per spool. It can also configure compatible CFS slot metadata from a mapped spool and the printer's own material library.

## Operating Context

A local web service connects to Moonraker, Spoolman and the printer's Creality LAN interface. A tested setup uses a rooted K1 SE with CFS and a Proxmox container. The owner may switch between the computer and the printer.

## Capabilities and Constraints

- Up to four boxes of four slots. Physical presence, reported material and color, spool assignment and accounting are distinct facts.
- Spoolman owns inventory weights. The service sends length and keeps local weight references separately.
- Mapping works independently of printer writes. Profile preferences, manual preview and apply, and optional application on mapping have different effects.
- Preserve separate permissions, idle and slot checks, preview expiry, verified readback and handling of uncertain writes.
- Preserve live and post-print sync, per-slot history, audit evidence, report export and guarded recovery. Never infer permission to retry from a discrepancy.
- The existing app uses FastAPI and plain HTML, CSS and JavaScript, with English UI and light and dark themes.

## Evidence on Hand

README.md documents the flows. static/app.js and static/index.html implement the interface. audit_policy.py and cfs_materials.py define important limits. A real example is a mapped PLA spool with yellow in Spoolman and black in the printer. The same material can still have a color mismatch.

## Product Principles

- Keep the physical slot and inventory identity traceable throughout a print.
- Explain exactly what would change and where, before any write.
- Distinguish missing evidence from a confirmed mismatch.
- Show the outcome of a change and preserve evidence for later review.
