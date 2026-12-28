# Changelog

Notable changes to `helios-broadcast`. Earlier releases: the git history.

## 0.3.0 — 2026-12-27

### Changed
- **An episode is made only about a product with at least four screens of its own** (`<repo>-shot-*` in an asset
  root), and not when it opens with, or mostly shows, images of the last three episodes. Products used to share one
  hero recording, so consecutive episodes looked the same.
- The product asked for stays first in the script; its next episode opens with another screen.
- Each segment shows its own product screen, and a product of the last three episodes is not picked again.

### Fixed
- Captions on Linux were drawn with a 10-pixel bitmap font because the font path existed only on macOS.
- When YouTube refuses an upload because the channel's daily limit is reached, renders and uploads pause for 6 hours.
  Before, the same job was rendered again on every cycle.
- The metadata reviewer reads the whole description, not its first 500 characters, and a long description is cut at a
  space, so a link is not blocked or published half-written.
- The container image starts without a mounted volume. `/data` did not exist in it and the service user could not create
  it, so `helios serve` stopped with "Permission denied: '/data'"; a new named volume was not writable either.

## 0.2.2 — 2026-11-08

### Fixed
- **A video an operator withdrew is not published again.** The worker could read its backlog before an operator hid
  a video, and then publish it anyway. Publication now takes a per-job lock that the worker and the operator CLI
  share, and re-reads the job before it acts; withdrawn videos have their own status, `unpublished`. At startup,
  jobs waiting for approval whose history is uncertain are not published automatically. Making a scheduled video
  private also cancels its scheduled release.
- Rendering needs `edge-tts>=7.3.1`: the Edge read-aloud service answers 7.2.8 with 403 (2026-11-05). `pillow>=13.0.0`.
