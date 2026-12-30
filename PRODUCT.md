# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Stack

Python + pywebview desktop shell; UI is static HTML/CSS/JS in `ableton_live_setlist_builder/web/`.

## Users

Live musicians and DJs preparing a gig set from several Ableton Live Library sets (one song per set). They work at a desk before a show under dim studio lighting, with Ableton Live installed but closed for the target file.

## Product Purpose

Merge multiple Ableton Live library sets into one gig set as Session-view scenes in setlist order, with per-song transposition and safe, validated writes. Success means the musician can build a gig set in minutes without corrupting existing scenes.

## Positioning

Ableton Live-native set merging that preserves scenes, clips, automation, tracks and group structure, validates before writing, and always backs up the original — something generic file tools cannot do.

## Operating Context

Desktop app launched via `run.command` / `run.bat` or the packaged macOS app. Used alongside Ableton Live 11/12; the gig set must be closed in Live while merging. Interface language is English.

## Capabilities and Constraints

- Add any number of library sets, reorder them, per-song transpose (-12..+12) with warp rules.
- Pick a target gig set; append or prepend; auto separator scene after each song.
- Track mapping by name + type, manual mapping dialog for unmapped tracks, groups preserved.
- Atomic write with automatic `Backup/` copy; report after run.
- pywebview bridge provides file dialogs and merge API; cannot run in a plain browser.

## Brand Commitments

The user asked for the app to look like it was created by Ableton Live — Ableton Live's own product design language (Live's Session View workspace, neutral dark gray panels, compact precision controls, Ableton Live orange used sparingly as an accent). Inferred from the explicit request.

## Evidence on Hand

`docs/screenshot.png` (stale), README describing all behavior, source CSS/JS in `ableton_live_setlist_builder/web/`.

## Product Principles

- The setlist is the source of truth; every screen should make order and consequences legible.
- Never surprise the file: validate, show, back up, then write.
- Precision over decoration; Ableton Live users expect a tool that feels native to Live.

## Accessibility & Inclusion

No confirmed standard. Follow WCAG AA (4.5:1 text, keyboard-operable modal, visible focus, ≥11px functional text) as a baseline.
