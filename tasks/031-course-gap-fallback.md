# 031 — GPX fallback between unresolved gaps

## Scope

GPX reconstruction assumes the course endpoints are the activity start and
finish in the matched direction. Disclose the assumption in the repair report.
Only use an assumed endpoint when the GPX path is traversable within the recorded
active time. The Integrity Detector continues to derive its evidence from FIT alone.

After the existing GPX and OSM stages, try joining adjacent unresolved gaps in the
same continuity block. Use the existing GPX alignment and traversal checks, and
require a qualified FIT distance or speed profile for this fallback. Preserve
trusted FIT points and any intervening point reachable from both applicable bounds
under the configured physical speed ceiling and error budget. An assumed endpoint
may supply a bound only for a complete, validated fallback candidate. Positions
excluded under that assumption are replaced only when that candidate is written.

## Acceptance

- Adjacent unresolved gaps can be restored using a reachable GPX finish.
- The fallback preserves physically reachable off-course observations and refuses
  a GPX finish that cannot be reached in the recorded time.
- GPX does not change detector output or the independent invalidation mask.
- Reports identify the endpoint assumption, unreachable finish and number of
  original positions replaced by the fallback. FIT diff shows the written edits.
- Source bytes, timestamps, and unrelated FIT fields are preserved. FIT-only
  processing and existing GPX and OSM candidates keep priority.
