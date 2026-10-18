# bcmpfix v2.0.1

v2.0.1 supersedes the withdrawn v2.0.0 release. It retains the v2.0.0 network
hardening and reliability changes, fixes the multi-client join regression found
after that release, and includes the completed scoring, scoreboard, team and
game-flow script fixes.

## Multi-client join fix

- Connect admission no longer treats the stock Connect UID as globally unique.
  It identifies pending players by source IP and UID, so independent stock
  clients that use the same default UID can join the same host.
- Duplicate traffic from the same source IP and UID remains rejected.
- The multiplayer Harness now fails when any started client does not reach the
  `ingame` state, preventing this regression from passing a release run again.

The original `TGNetPlayer` state does not retain the source port needed to
distinguish two clients that have both the same source IP and UID. That exact
combination therefore remains ambiguous and the second connection is rejected
fail-closed. In practice, this can affect multiple unmodified clients behind
the same NAT when they also use the same stock UID.

## Script fixes

The following options are enabled by default and can be controlled separately
in `bcmpfix.ini`:

- `FixScoring`: corrects killer attribution, duplicate damage accounting,
  projectile ship classes, self-kills, end reasons and score reset.
- `FixScoreboard`: keeps late joiners, ordering and departed-player entries
  consistent.
- `FixTeams`: corrects team lookup, friend/foe classification, team chat, team
  kills and starbase friendly fire.
- `FixGameFlow`: corrects dedicated-server start, game-limit reset, round clock
  restart and host-authoritative END_GAME handling.

## Network hardening and reliability

This release includes the v2.0.0 transport and GAME-message validation,
authenticated sender/ownership checks, bounded input and collision validation,
guaranteed-message ACK retention, bounded disconnect waits, sequence-wrap
cleanup and living-ship respawn lookup.

## Verification

- `join-guard-six`: one host and five clients completed with process return
  codes `[0, 0, 0, 0, 0, 0]`; every client reached `ingame`.
- `join-guard-identity-green`: one host and two clients passed with the guard
  enabled.
- `join-stock-control`: one host and two clients passed with the fixes disabled.
- `join-guard-identity-attack`: malformed and forged traffic was rejected,
  including the required Collision rejection `opcode=0x15 len=26`.
- The final MSVC x86 DLL Build, Python Harness compile and `git diff --check`
  passed.
- An independent focused review reported no remaining finding in the changed
  Connect-identity path.
