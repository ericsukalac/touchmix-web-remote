# The TouchMix-8/16 control protocol, as understood here

QSC publishes no specification. **Everything on this page was worked out by
the [Touchmix-Revive](https://github.com/PupaboiFuccmin/Touchmix-Revive)
project**, from captures of the official Android app talking to a TouchMix-16
on firmware 3.0.9551. Its `docs/PROTOCOL.md` is the original source and goes
deeper in places. This page restates what this project relies on, in the
shape the code uses it.

This project has confirmed a small part of it against one real TouchMix-16,
on that same firmware (December 2026): finding the port, the greeting, the
transfer of the settings and access files, faders that track the mixer, and
the layout of the settings file, from a copy of that mixer's own. Where
something is a guess, it says so.

## Transport

* Plain TCP. Not HTTP, no TLS.
* All integers are little-endian; floats are 32-bit IEEE 754.
* The mixer picks its control port itself. It has been seen on 42217 and,
  after a reboot, on 54596; a second mixer was on 51686. All three are in
  the range Linux hands out for "any free port" (32768–60999, up to 61000 on
  older kernels).
* The mixer advertises the port over mDNS/DNS-SD as service
  `_ds2inet._tcp`. The TXT record carries the device type.
* On its own Wi-Fi network the mixer is 192.168.1.1. It can also join an
  existing network, and then has whatever address that network gives it.
* A real TouchMix-16 answered a ping while connection attempts to 42217 and
  54596 got no answer at all (seen once, December 2026, from this project).
  So it probably says nothing on a port it does not serve, where most
  devices refuse the connection. A search for its port cannot take silence
  to mean that nothing is there.

`tmremote/discover.py` finds the mixer in four ways, from quick to slow:

1. The usual mDNS question, sent by multicast to the whole network. Not
   possible from an app on iOS, which may not send multicast without a
   special entitlement from Apple, and blocked on some networks.
2. The same question sent to the mixer's address alone, by ordinary unicast
   UDP to port 5353 (RFC 6762, sections 5.5 and 6.7). mDNS responders answer
   it like the multicast one. This needs the mixer's address but no
   multicast. Checked against Avahi, and a real TouchMix-16 answered it at
   once (seen from an iPad, December 2026).
3. With no address given (since 0.1.11): that question sent to every other
   address of the network this device is on, one small packet each, a few
   milliseconds apart. Whatever is no mDNS responder ignores it. Only
   private networks (10.x, 172.16 to 172.31, 192.168.x) are asked, at most
   1021 addresses, and the addresses nearest this device's own first. A
   round that finds nothing is repeated after 10 seconds, then 20, 40 and
   every 60. The address the mixer had last time is asked before a round.
   Not yet tried against a real mixer from an iPad.
4. Connecting: the mixer speaks first, so a port that greets with a hello
   message is the one. Ports 22, 23 and 12865, where the mixer runs other
   services, are never tried. Only done with an address to go on.

## Framing

Every message starts with the same 6 bytes:

| Offset | Type | Meaning |
|--------|------|---------|
| 0 | u16 | type |
| 2 | u16 | subtype |
| 4 | u16 | length of the whole message, header included |

One TCP segment often holds several messages, and one message often spans
segments.

## Messages

| Type.subtype | Direction | Meaning |
|--------------|-----------|---------|
| 1.3 | both | Hello: who is talking. The mixer sends its own first |
| 2.2 | mixer → client | Session. Meaning unknown |
| 3.4 | mixer → client | A piece of a file |
| 4.2 | mixer → client | One parameter value, unsolicited |
| 5.1 | both | Parameter changes |
| 6.1 | client → mixer | Poll: a request for meter levels |
| 7.1 | mixer → client | The levels asked for. Also sent unasked, with a number no poll has: a list of what has clipped (see Clip notices) |
| 8.3 | both | An action. Touchmix-Revive worked out its layout and uses it for scene recall. This project sends none; one that arrives is noted in the log by its numbers |
| 9.1 | mixer → client | Seen once on a real mixer. Touchmix-Revive reads it as the new value of a text parameter, such as a song title. This project ignores it, and notes its size in the log |

### Hello (1.3)

```
u32 1
u16 3
u16 name_len
u16 0
u16 name_len + suffix_len
name, then suffix (no terminator)
```

The mixer's hello carries its name and its product code (`MicroX16` for the
TouchMix-16). The client answers with its own name and a suffix made of that
product code and a client type; the Android app sends
`MicroX16-AndroidTablet`, and so does this project.

The client's name matters: the mixer files access rights under it.

### File transfer (3.4)

After the hellos the mixer sends two files, in chunks of up to 1012 bytes:

```
u32 offset
u16 len
data
```

* offset `0xFFFFFFFF`: start of a file; data is the file name
* offset `0xFFFFFFFE`: end of the file
* anything else: data belongs at that position

Names ending in `.dscomp` are zlib-compressed.

1. `NH<n>-config.xml.dscomp`: the mixer's complete state.
2. `<client name>.settings.dqx.dscomp`: this client's settings, including
   what it is allowed to control.

### The config file

```xml
<Config Version="3.0.9551" Name="UI">
  <Channel Type="1" Instance="0" Version="0" Name="In 1">
    <Effect Type="26" Instance="0" Version="0" Name="Control">
      <Parameter Type="41" Instance="0" name="Fader" value="-3.0" Index="314" />
      <Parameter Type="165" Instance="0" name="Name" value="0" Index="…" text="…" fields="-1" delimiter="" />
```

Every parameter of the mixer is listed with its name, its value in real
units (dB, Hz, …) and its `Index`, which is the ID used on the wire. This is
why nothing needs hard-coding: the layout can be read from the file.

What follows is from one file, saved with `--dump-config` from a TouchMix-16
with firmware 3.0.9551:

* 71 top-level blocks and 5694 parameters, numbered 0 to 5693 without a gap.
* The blocks: `Main`, `Global`, `In 1`…`In 16`, `Stereo In 17/18` and
  `19/20`, `Aux 1`…`Aux 6`, `Aux 7/8`, `Aux 9/10`, `FX 1`…`FX 4`, `2-Trk PB`,
  `2-Trk Rec`, `DCA 1`…`DCA 8`, `Mute 1`…`Mute 8`, `FX Mute`, `Talkback`,
  `Security`, `Auth`, `U1`…`U16` (the user buttons) and `Rta Local`.
* A block's parameters are not one run of numbers. An input has its strip and
  processing in one range and its sends and group assignments in a much later
  one.
* `Type` is a code for the kind of parameter: 41 a fader, 2 a mute, 31 a cue
  button, 4 a pan, 110 and 111 an aux and an FX send, 219 a send mute, 14 a
  band switch. The code does not fix the range: EQ gain, output gain and
  compressor makeup gain are all type 3.
* Text parameters (names, presets, the network and password fields) carry
  `text`, `fields` and `delimiter`.
* Inside a block: inputs have `Control`, `Lo-Cut`, `Hi-Cut`, `Gate`, `Comp`,
  `EQ` and `De-Esser` (stereo inputs have no de-esser). Outputs have
  `Control`, `Comp` (a limiter), `EQ`, `GEQ`, `Anti FB`, `Room Wizard`,
  `Speaker`, `Lo-Cut` and `Hi-Cut`; the two stereo auxes have no `GEQ`,
  `Anti FB` or `Room Wizard`. FX returns have `Control`, `HPF`, `EQ`, and one
  effect per FX engine with all of its settings: `Chorus`, `Delay`,
  `Mono Delay`, `PitchShift`, `D-Reverb`, `L-Reverb`, plus `Editor`. `Global`
  has `Transport`, `FileMan` (saving and recalling, going by the names in
  it), `Misc Input`, `Misc Output`, `Pitch Correct Insert` and `Control`.
* **Filters have two switches.** Every `Lo-Cut`, `Hi-Cut` and `HPF` effect
  has `FxEnbl` and `BndEnbl`. `FxEnbl` is 1 in all of them. `BndEnbl` is what
  differs between channels, so that is the filter's on/off, and this project
  never writes `FxEnbl`. Confirmed on a real TouchMix-16: writing `BndEnbl`
  moves the low-cut and high-cut switch in QSC's own app, and switching it
  there is reported back as `BndEnbl`.
* **What the lights of a strip follow.** `Gate > Enable` and `Comp > Enable`
  are the G and C (on outputs L) of the mixer's screen. `Control > Phantom`
  is phantom power. `Control > Source` is taken to be 1 where the channel
  plays a recorded track; `Control > Tracking` has the same value on every
  input of that file. On a real TouchMix-16 both lights were then seen to
  be right: `Source` on the channels QSC's app marks as playback, and
  `Phantom` going on when phantom power was switched on in that app. This
  project shows `Source` and never writes it. `Phantom` it writes since
  0.1.6, as a switch (0 or 1), and on that mixer this switches phantom
  power as expected.
  The exact wire value the mixer reports for "on" has not been read from a
  log; anything from 0.5 counts as on.
* **Anti-feedback.** `Anti FB` (Main and Aux 1 to 6) has 49 parameters:
  `Next`, `Reset`, `Simple`, `Rta Channel Select`, `State`, `Pink Level`,
  `Depth`, `Width`, then `FxEnbl` and eight filters of `BndEnbl`, `Freq`,
  `Gain`, `Q`, `Type`. This project takes `FxEnbl` for the "Filters In/Out"
  button of that screen and shows it as the AF light of the strip. That
  began as a guess from the names, which the file could not settle: `FxEnbl`
  is 1 in every effect that has one (`EQ`, `GEQ`, `Anti FB`, `Room Wizard`,
  the filters), and the seven `Anti FB` blocks are alike, all filters at
  0 dB. On a real TouchMix-16 the light then followed the mixer's
  anti-feedback setting on Main and on the auxes, so `FxEnbl` is that
  switch. This project shows it and never writes it.
* A channel's `Mute` carries two more attributes, `AssignMask` and
  `MasterMask`. In that file `AssignMask` repeats the channel's group
  assignments on all 32 channels that have any: bits 0 to 8 for `Mute Asn1`
  to `Mute Asn9`, bits 9 to 16 for `DCA Asn1` to `DCA Asn8`. Not used by
  this project.
* `2-Trk Rec` has a fader (type 41) and a cue button (type 31) like any
  other strip, plus the record source, arm and pre/post switches.

Three things to be careful with:

* **The file contains the mixer's Wi-Fi password and security passwords in
  plain text.** Every client receives them. Never log or forward the file
  unredacted.
* Device names are in it too, and not only in `Global`, `Security` and
  `Auth`: `Rta Local > Used by device` names the device that last used the
  analyser.
* The send mutes that follow `AuxSend7/8` and `AuxSend9/10` are labelled
  `AuxMute6` and `AuxMute7`. The mute that belongs to a send is the parameter
  at the send's index + 1, whatever it is called. (The real file has exactly
  this, on all 23 channels that have sends.)

### Access

A client name the mixer has not seen gets no rights. The mixer still sends
it everything, but **silently ignores what it writes**; there is no error
message. Rights are granted on the mixer's own screen (Menu → Remote Control
→ Devices in QSC's documentation) and are listed in the client's settings
file under `Effect Name="Access"`. This project reconnects to pick up a
change ("Check again" on the page); whether the mixer also announces it to a
connected client is not known. A real mixer has been seen to send the access
file a second time in the middle of a session, with the same rights in it;
what prompted that is not known.

QSC's support pages warn that apostrophes, dashes and commas in a device
name cause errors, so this project uses letters and digits only.

### Parameter changes (5.1)

```
u32 count
u16 byte length of the entries
count × ( u16 id, u16 tag, f32 value )
```

`value` is always normalised to 0…1; see the next section. `tag` is 0 in
what clients send. The mixer uses the same message to report changes made
elsewhere.

**Never send more than 16 entries in one message.** A 196-entry message made
a real mixer stop answering and reboot. For the same reason this project
never replays queued changes after a reconnect: it reloads the mixer's state
instead.

### Poll (6.1 / 7.1)

A poll asks for meter levels. Touchmix-Revive worked this out (its
RESEARCH.md, "Meters"), with a synthesizer on two inputs of its mixer.

```
request (6.1):  u32 sequence number
                u32 length of what follows, plus 2
                03 00 0a 00 03 00
                one entry of four bytes for each level wanted

reply (7.1):    u32 the request's sequence number
                u16 number of bytes that follow
                f32 Main left
                f32 Main right
                f32 one level for each entry, in the request's order
```

The entry `00 kk 01 00` asks for the level of input kk + 1, measured before
that input's fader and mute. Main's two levels are after Main's fader and
mute, and come with every reply, asked for or not.

An entry's second and third bytes are the numbers the mixer's settings file
gives the channel's block: `<Channel Type="1" Instance="kk">` is input
kk + 1. Three things say so. The entries for the inputs fit. The lists of
what has clipped (see Clip notices) name channels the same way, and there
the numbers of other blocks fit as well. And the official app's unexplained
entries (below) carry the numbers of the 2-Trk PB block. So an entry is:

```
u8  which of the block's meters: 00 in every entry seen but one
u8  the block's Instance
u8  the block's Type
u8  00
```

The blocks of a TouchMix-16 on firmware 3.0, from its settings file:

| Block | Type | Instance | Stereo |
|-------|------|----------|--------|
| In 1 to In 16 | 1 | 0 to 15 | no |
| Aux 1 to Aux 6 | 2 | 0 to 5 | no |
| Main | 3 | 0 | yes |
| DCA 1 to DCA 8 | 7 | 0 to 7 | |
| FX 1 to FX 4 | 8 | 0 to 3 | yes |
| Mute 1 to Mute 8, FX Mute | 12 | 0 to 8 | |
| Stereo In 17/18 and 19/20 | 14 | 0 and 1 | yes |
| 2-Trk PB | 15 | 0 | yes |
| Aux 7/8 and 9/10 | 16 | 0 and 1 | yes |
| 2-Trk Rec | 18 | 0 | yes |

"Stereo" is the block's own `Is stereo` parameter. The file has more blocks
(Rta Local 5, Talkback 10, Global 13, Security 19, Auth 20 and the user
buttons, 21); they have no meter on the mixer.

A level is a place on the mixer's own meter: 0.0 with nothing lit, 1.0 with
all of it. Touchmix-Revive took it for a linear amplitude, and so did 0.1.8
of this project; a real TouchMix-16 says otherwise. With a steady signal
raised step by step, the levels it sent were:

| The mixer's own meter | Level |
|-----------------------|-------|
| lights its first segment | 0.010 |
| stands at its 0 mark | 0.776 |
| lights its last yellow segment | 0.977 |
| shows clipping (the whole meter turns red) | 1.0 |

In QSC's app that meter has 48 segments: 37 green ones up to the 0 mark,
ten yellow ones and a last one. A screenshot taken at 0.977 has 47 of them
lit. Lighting the nearest whole number of segments, round(48 · level),
gives 37, 47 and 48 for the last three rows, and the first row is at the
step from none to one (0.0104). The page draws its bars this way.

The meter is linear in decibels: 2 % of its height to a decibel, 50 dB from
bottom to top. The same mixer's Main fader, held against Main's level under
a steady signal (Main's level is taken after that fader):

| Main fader | Level |
|------------|-------|
| +10 dB | 0.966 |
| +5 dB | 0.868 |
| 0 dB | 0.766 |
| -10 dB | 0.566 |
| -20 dB | 0.366 |
| -30 dB | 0.166 |
| -40 dB | 0 |

So a level is `(level - 37/48) · 50` decibels from the meter's 0 mark, and
the meter runs from about 38.5 dB below that mark to about 11.5 above it.
The 0 mark itself is known to about half a decibel: this table has it at
0.766, the one above at 0.776, and the 37th segment ends at 0.771. It is
not 20 · log10(level), which would put the 0 mark 2.2 dB under clipping.
The page gives levels in decibels from the 0 mark and marks every 10 dB
beside its bars.

The official app's 52-byte poll has eight entries, for inputs 1 to 8, and
its reply is 46 bytes: 4 + 2 + 10 levels. The app sends about one poll every
80 ms and takes turns between three requests: that one, one with no entries
(Main only), and one with the entries `00 00 0f 00` and `0a 00 0f 00`.
Type 15 (`0f`), Instance 0 is 2-Trk PB, which is stereo. So the third
request is taken to ask for playback's left and right level, the first byte
telling the two apart: 00 for the left side, or the only one, and `0a` for
the right. That reading is a guess that fits; no reply to it has been seen.

This project sends two requests in turn, one every 100 ms: the app's own for
inputs 1 to 8, and the same message with the entries for inputs 9 to 16
(`kk` = 8…15). Touchmix-Revive's client does the same, and a TouchMix-16 on
firmware 3.0.9551 answers it, there and for this project. Nothing else is
asked unless the bridge is started with `--more-meters` (below). If the
mixer does not answer the second request, the bridge stops sending it for
the rest of the run. Before the mixer's settings have arrived, and with
`--no-meters`, only the first request is sent; the poll is also what keeps
the session alive.

Touchmix-Revive tried entries past input 16 (`00 10 01 00` and up) and got
silence and one value that is no input level. That fits: there is no block
of Type 1 with an Instance above 15. The stereo inputs are Type 14.

#### The other channels (`--more-meters`, since 0.1.11, a trial)

With `--more-meters` the bridge also asks for the levels of every other
block that has a strip on the page: the stereo inputs, 2-Trk PB and Rec, the
FX returns and the aux outputs. It is off unless asked for, because no real
mixer has answered these requests yet: they are built from the layout
above, not copied from the official app, apart from the one for 2-Trk PB.

* An entry is `00 Instance Type 00`; a stereo block gets a second one,
  `0a Instance Type 00`.
* A request never has more than eight entries, the size of the app's own.
  On a TouchMix-16 that makes four: the stereo inputs with 2-Trk PB and Rec
  (8 entries), FX 1 to 4 (8), Aux 1 to 6 with Aux 7/8 (8), and Aux 9/10 (2).
* Every other poll is still one for the inputs. The polls between go to the
  requests whose channels a page is showing (the page says which strips are
  on screen), and now and then to the others, so that their clip lights
  are not missed.
* A request the mixer leaves unanswered 20 times, or that a connection ends
  on before it was ever answered, is not sent again in that run. A level
  that is not a number from 0 to 1.5 takes that one channel's meter away
  for the run. Both are in the log, and under `meters` in `/api/debug`.
* The log has the first raw reply to each request and, when the session
  ends, how often each was sent and answered.

What is not known until a mixer has answered: whether it answers at all for
these blocks, whether `0a` is the right side, and where each level is
measured (an aux output's is expected after its fader, like Main's).

What a real mixer's replies looked like to a version that read them wrong is
worth keeping, because it confirms the layout from a second mixer. Up to
0.1.7 the bridge took the levels to start at byte 8 of the reply, two bytes
late. With a signal on one input at a time, the value in that input's place
was mostly zero and now and then huge or tiny, for example
-6.901515719015995e+28, which is `00 00 5f ef` in the reply. Those are the
upper half of one level (zero: the input before it was silent) and the lower
half of the next: the sixteen bits of a level that change the most. Read
from byte 6, the same bytes are Main left and right followed by one sensible
level per input. Inputs 9 to 16 never showed anything because they were
never asked for.

`/api/debug` gives, under `meters`, the levels as they came (to a
thousandth), the sizes of the replies seen, and the last reply in
hexadecimal, grouped as above.

### Clip notices (7.1, unasked)

A real TouchMix-16 also sends 7.1 messages that answer no poll. Their first
four bytes, where a reply has the poll's sequence number, are a fixed
number instead. Two have been seen, in the log of 0.1.9:

```
aaaaaaaa 7000  then 112 zero bytes         once, at the start of the session
99999999 0800  ff000100 ff010200           when input 1 began to clip
99999999 1000  ff000100 ff000200 ff010200 ff020200     three times, 80 ms apart
```

The second kind is a list of what is clipping: after the number comes a
16-bit count of the bytes that follow, then entries of four bytes. An entry
is a poll's entry for that block with `ff` in front: `ff Instance Type 00`
(see Poll for the numbers). `ff kk 01 00` is input kk + 1, `ff kk 02 00` is
Aux kk + 1, and `ff 00 03 00` is Main. So the lists above say that input 1
clipped, and with it the aux outputs it was sent to. The first kind has
room for 28 such entries or for 28 levels, all zero. It may be the same
list for another state.

A log of 0.1.10 shows the rest. With Main driven into clipping:

```
99999999 0800  ff000300 ff000300           19 times in 1.5 s, about 80 ms apart
```

* Main is named twice, once for each side. Both of Main's levels stood at
  the top of the meter at the time.
* The list comes only while something clips. After those 1.5 seconds the
  mixer sent no such message, and nothing else either, for the 31 seconds
  the session went on, though its own clip indicator stays lit until
  cleared.
* So nothing is sent when Clear Clip is pressed, on the mixer or in QSC's
  app: every device keeps its own clip lights and clears its own.
* The list does not name everything whose level is at the top. In that
  session an input's level reached 1.0 as well and only Main was named. So
  a clip light cannot go by the lists alone.

Touchmix-Revive found in the official app's code that the mixer sends 8.3
actions with the codes 10, 14, 15, 18, 28, 29, 31, 34, 43 and 45, some of
them for "alerts, clear clips and so on", not decoded. None has arrived in
this project's sessions.

What this project does with it:

* A channel with a meter on the page gets its clip light when its level
  lights the meter's last segment, or when the mixer names it in such a
  list and had not named it in the half second before. A light stays on
  until someone clears it on the page. Since 0.1.11 that goes for Main as
  for the inputs, and with `--more-meters` for the other channels.
* A name that merely stays in the list does not bring back a light that was
  cleared on the page, or a signal that goes on clipping would keep the
  light on while someone is trying to clear it.
* Clearing is the page's own business, as it is each device's with QSC's
  app. Nothing is sent to the mixer. (The parameters `Global > Misc Input >
  Clear clip` and `Clear solo` exist in the settings file; nothing here
  needs them.)
* The log has every change of the list, by the blocks' names ("In 12, Aux
  1"), a line when the lists stop (how many came, over how long), and any
  8.3 or other unused message by its kind, size and numbers. Text in such a
  message is never logged.

## Values on the wire

Wire values run from 0 to 1. What they mean in real units depends on the
control. The curves below are Touchmix-Revive's measurements; the full table
is `tmremote/curves.py`.

| Curve | Real value for wire value x |
|-------|-----------------------------|
| fader | `dB = 67·x^0.69 − 55`. 0 is −∞, about 0.7512 is 0 dB, 1 is +12 dB |
| switch | on at 0.5 and above |
| linear | `lo + (hi − lo)·x` |
| exponential | `lo·(hi/lo)^x` |
| exponential with offset | `lo + (hi − lo)·(r^x − 1)/(r − 1)` |

| Control | Curve and range |
|---------|-----------------|
| Channel, aux, FX and DCA faders; aux and FX sends | fader |
| Mute, cue, polarity, enables, group assignments | switch |
| Pan, balance | linear −100…100 |
| Input trim | linear −15…+15 dB (stereo inputs 0…+12 dB) |
| Playback digital trim | linear −12…0 dB |
| Output gain | linear −10…+20 dB |
| EQ frequency | exponential 20 Hz…20 kHz |
| EQ gain, graphic EQ bands | linear −15…+15 dB |
| EQ Q | exponential 0.4…4 |
| Low cut | exponential 20 Hz…2 kHz |
| High cut | exponential 1…20 kHz on inputs, 50 Hz…20 kHz on outputs |
| Gate attack / release / hold | exponential 0.5…50 ms / 10…2000 ms / 10…2000 ms |
| Gate attenuation | linear 0…100 dB |
| Compressor ratio | exponential 1…20 on inputs, 5…100 on output limiters |
| Compressor attack | exponential 0.5…50 ms on inputs; exponential with offset 0…25 ms (r = 100) on outputs |
| Compressor release | exponential 50…1000 ms |
| Compressor make-up gain | linear 0…20 dB |
| De-esser amount / frequency | linear 0…10 / exponential 1…10 kHz |

Controls without a known curve (compressor mode, EQ band
type, the FX engines' parameters, and more) are neither shown nor written by
this project.

## Not known

* What message 2.2 means.
* Whether a real mixer answers for the meters of anything but Main and
  inputs 1 to 16, asked for by the numbers of their blocks, and whether
  `0a` in an entry's first byte is a stereo block's right side (see Poll).
  A log made with `--more-meters` would show both.
* Whether a level can go above 1.0.
* What the message numbered `0xaaaaaaaa` is (see Clip notices).
* How a client clears the mixer's own clip indicators, and its cues, in one
  go. The page's Clear cue switches off each cue that is on, one parameter
  each; its Clear clip is for the page's lights, as the mixer's is for the
  mixer's.
* Why a real mixer once answered with a reply that held no levels (seen by
  0.1.7 as an empty list, with one input at full level, and not by 0.1.8).
* What message 9.1 is on this mixer. One arrived in a session; Touchmix-Revive
  reads it as the new value of a text parameter, such as a song title.
* How scenes are recalled and how the recorder is driven (the `Global >
  FileMan` parameters look related).
* Whether the mixer echoes a change back to the client that made it.
* Whether one client name can hold more than one connection.
* The mixer also listens on TCP 22, 23 and 12865. Untried, and best left
  alone.
* TouchMix-8 and other firmware versions: expected to be the same, untested.
* TouchMix-30 Pro: a different product generation, probably a different
  protocol.
