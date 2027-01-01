# Q-SYS Zones for Music Assistant

Controls the audio zones of a Q-SYS Core from [Music Assistant](https://music-assistant.io). Every
zone becomes a player with its own volume, mute and source, and zones can play music together.

It talks to the Core itself, over QRC, the remote control protocol of Q-SYS (TCP port 1710). It
needs no plugin in the design and no Home Assistant, and it changes nothing in the design.

## What you get

| In Music Assistant | On the Core |
|---|---|
| Volume of a zone | The `gain` of its gain block, in a dB range you set |
| Mute | The `mute` of its gain block |
| Source | The input its router output selects (`select.N`) |
| Stop on a source that is not Music Assistant | The router output is muted: the zone is off |
| Playing music on a zone | The zone is routed to the input that carries Music Assistant |
| Grouping zones | They share the same input, each with its own volume |

It works both ways. A change on a wall panel, a kiosk or in Q-SYS Designer shows in Music Assistant
within a second, and a zone that somebody gives another source leaves its group.

A zone whose router output is muted counts as off. It shows as muted, and unmuting it turns it on.
Connecting, restarting and removing the provider write nothing to the Core.

## One stream at a time

The Core receives Music Assistant on one input, so the zones can hear **one piece of music from
Music Assistant at a time**. The zone that starts it leads, and the others join its group. Zones
that do not join keep their own source, such as a radio or a microphone.

While one zone plays, another zone can not start something else: you get a message that says who is
playing. To have new music take the place of the old instead, turn on
**Let a zone interrupt another zone** in the settings.

To play everywhere with one player, save a group of the zones in Music Assistant. It shows each
zone with its own volume. Its own slider moves all of them and keeps their balance, and playing on
it moves every zone in it to Music Assistant. Zones stay on that input when the music stops.

Muting the whole group and unmuting it again also unmutes zones that were muted before.

## What the design needs

- A router block whose outputs feed the zones, one output per zone, with a code name.
- A gain block per zone, with a code name.
- **Script Access** set to `All` or `External` for those blocks.
- To play music: a Music Assistant player whose sound arrives on an input of that router. That can
  be any player, such as the stream receiver of the design through Home Assistant, or a small
  streamer on a line input.

With access control on, the provider also needs a user who may use external control, and its PIN.

## Set it up

1. In **Settings**, add the player provider **Q-SYS Zones**.
2. Enter the address of the Core. The user name and password are for a Core with access control.
3. Describe the zones, one entry each, as `Name = router output`:

   ```text
   Office = 1
   Play Room = 2
   Terrace = 3 : SpareGain2
   ```

   The gain block is found by the first word of the name, so `Office` finds `OfficeGain`. When the
   name does not tell, or more than one block fits, add the code name after a colon.
4. Enter the names of the router inputs in order. They are the sources you can pick.
5. To play music, enter the number of the input that carries Music Assistant, and pick the player
   that feeds it. Leave these out to control the zones only.

Saving checks all of this against the design that runs on the Core, and says what does not fit.

The levels in dB at volume 0 and volume 100 are in the settings of the provider: −60 and 0 dB at
first. Music Assistant never sets a zone louder than the level at volume 100. A zone that somebody
turned up further on a wall panel stays there until you change its volume.

## When something is off

| What you see | What to check |
|---|---|
| The design has no component "..." | The code name, and that Script Access is `All` or `External` |
| The Core asks for a user name and password | Access control is on: enter a user and PIN |
| This Core is on standby | With a redundant pair, enter the address of the active Core |
| Zones are unavailable | The Core is off, restarting, or got a design without these blocks. They come back by themselves |
| Music plays, but the zone is silent | The number of the input that carries Music Assistant |

The provider uses one of the four change groups a Core has. When none is left, it reads the zones
once a second instead.

## Develop it

`uv sync`, then `uv run pytest`. The tests start a real Music Assistant server and a simulated Core
([tests/simulated_core.py](tests/simulated_core.py)), and need ffmpeg 8 or newer. To click around
without a Core, run `uv run python -m tests.simulated_core` and `scripts/run.sh`, and add the
provider with the address `127.0.0.1`.

This is a community project. It is not made or supported by QSC or by Music Assistant.

## Licence

Apache-2.0.
