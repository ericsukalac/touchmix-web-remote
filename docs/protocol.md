# The TouchMix-8/16 control protocol, as understood here

QSC publishes no specification. **Everything on this page was worked out by
the [Touchmix-Revive](https://github.com/PupaboiFuccmin/Touchmix-Revive)
project**, from captures of the official Android app talking to a TouchMix-16
on firmware 3.0.9551. Its `docs/PROTOCOL.md` is the original source and goes
deeper in places. This page restates what this project relies on, in the
shape the code uses it.

This project has confirmed a small part of it against one real TouchMix-16,
on that same firmware (December 2026): finding the port, the greeting, the
transfer of the settings and access files, and faders that track the mixer.
Where something is a guess, it says so.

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

`tmremote/discover.py` finds the port in three ways, from quick to slow:

1. The usual mDNS question, sent by multicast to the whole network. Not
   possible from an app on iOS, which may not send multicast without a
   special entitlement from Apple, and blocked on some networks.
2. The same question sent to the mixer's address alone, by ordinary unicast
   UDP to port 5353 (RFC 6762, sections 5.5 and 6.7). mDNS responders answer
   it like the multicast one. This needs the mixer's address but no
   multicast. Checked against Avahi, and a real TouchMix-16 answered it at
   once (seen from an iPad, December 2026).
3. Connecting: the mixer speaks first, so a port that greets with a hello
   message is the one. Ports 22, 23 and 12865, where the mixer runs other
   services, are never tried.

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
| 6.1 | client → mixer | Poll request |
| 7.1 | mixer → client | Poll reply |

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
<Config Version="…">
  <Channel Name="In 1">
    <Effect Name="Control">
      <Parameter Type="…" name="Fader" value="-3.0" Index="123" text="…"/>
```

Every parameter of the mixer is listed with its name, its value in real
units (dB, Hz, …) and its `Index`, which is the ID used on the wire. This is
why nothing needs hard-coding: the layout can be read from the file.

Top-level blocks seen: `In 1`…, `Stereo In 17/18`…, `2-Trk PB`, `Main`,
`Aux 1`…, `Aux 7/8`, `FX 1`…, `DCA 1`…, `Mute 1`…, plus `Global`, `Security`
and `Auth`.

Two things to be careful with:

* **The file contains the mixer's Wi-Fi password and security passwords in
  plain text.** Every client receives them. Never log or forward the file
  unredacted.
* The send mutes that follow `AuxSend7/8` and `AuxSend9/10` are labelled
  `AuxMute6` and `AuxMute7`. The mute that belongs to a send is the parameter
  at the send's index + 1, whatever it is called.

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

The official app sends a 52-byte request every 100 ms: a sequence number, a
length, and a fixed body (`03 00 0a 00 03 00` followed by eight entries
`00 NN 01 00`). The mixer replies with the sequence number and a list of
floats. These are probably meter levels; they have not been decoded. This
project sends the request as captured, mainly as a keep-alive, and shows the
raw reply at `/api/debug`.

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

Controls without a known curve (phantom power, compressor mode, EQ band
type, the FX engines' parameters, and more) are neither shown nor written by
this project.

## Not known

* What message 2.2 means.
* What the poll reply contains, and how meters are selected.
* How scenes are recalled and how the recorder is driven (the `Global >
  FileMan` parameters look related).
* Whether the mixer echoes a change back to the client that made it.
* Whether one client name can hold more than one connection.
* The mixer also listens on TCP 22, 23 and 12865. Untried, and best left
  alone.
* TouchMix-8 and other firmware versions: expected to be the same, untested.
* TouchMix-30 Pro: a different product generation, probably a different
  protocol.
