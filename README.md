# TouchMix web remote

An unofficial remote control for the QSC TouchMix-8 and TouchMix-16 that runs
in a web browser, for when the official iPad app no longer runs on your iPad.

![The main mix on an iPad-sized screen](docs/screenshots/main-mix.png)

> **Status: connects to a real TouchMix-16 from an iPad; the controls are
> being checked one by one.** With version 0.1.3 inside a-Shell
> (December 2026), the bridge found the mixer at once, loaded its settings,
> and the faders track the mixer. That mixer's settings file has since been
> held against everything the page assumes, and nothing in it disagrees.
> Checked against the mixer so far: the faders, the pan sliders, the
> 2-track record strip, the low-cut and high-cut switches, the phantom
> power switch, the strip lights for phantom power, gate, compressor,
> limiter, anti-feedback and playback, and the level meters of inputs 1–16
> and Main, whose bars closely track the ones in QSC's app, the clip
> lights of the inputs and Main, and the panel beside the Main fader with
> its arrows (on faders and on pan), FX Mute, Clear Cue and Clear Clip.
> The bridge also finds that mixer without being given its address, in a
> second or two, and the iPad's own name is accepted by it. That is one
> mixer: mutes, sends, EQ, dynamics and the rest are still to be compared
> with the mixer's own screen. The meters for the other channels (only
> when asked for, with `--more-meters`) looked right in a first trial
> there, which is not finished.
> Until all of that has been, treat a first run as a test, with the
> amplifiers off. Reports of what happens are very welcome.
> Details: [What is not known yet](#what-is-not-known-yet).

**Credit where it is due:** the mixer's control protocol was reverse-engineered
by the [Touchmix-Revive](https://github.com/PupaboiFuccmin/Touchmix-Revive)
project, from captures of the official Android app. Everything this project
knows about talking to the mixer comes from its notes. See [Credit](#credit).

This project is not made, endorsed or supported by QSC.

## How it runs

A small program (the **bridge**) talks to the mixer the way the official app
does, and serves a touch UI as a web page. No Apple developer account and no
App Store are involved. The bridge can run in two places:

```
on the iPad itself:    [ a-Shell app:  page  <-->  bridge ]  <-- Wi-Fi, TCP -->  TouchMix
on another computer:   iPad (Safari)  <-- Wi-Fi -->  bridge  <-- Wi-Fi, TCP -->  TouchMix
```

The bridge is needed because the mixer does not speak HTTP. Its control
protocol is a binary one over a plain TCP socket, and a web page cannot open
one: Safari has no API for it. So the bridge cannot live in the page itself,
but it can live on the iPad, in an app that runs Python.

## Quick start

### On an iPad, nothing else needed

Install the free [a-Shell](https://apps.apple.com/us/app/a-shell/id1473805438)
app, open it, and paste these two lines:

```sh
curl -LO https://github.com/ericsukalac/touchmix-web-remote/releases/latest/download/tmremote.pyz
python3 tmremote.pyz --demo --ipad
```

That opens the remote with a pretend mixer, to see that it works on your
iPad. For the real mixer, join the mixer's Wi-Fi and run
`python3 tmremote.pyz --ipad`. **[The iPad guide](docs/ipad.md)** has every
step, what to expect, and what to do when it does not work.

### On a computer

Needs Python 3.8 or newer and nothing else. (Before a release the tests are
run on 3.13, the version the iPad has. Up to 0.1.4 they were run on 3.8 to
3.14 as well; see [What is not known yet](#what-is-not-known-yet) for 0.1.5.)

```sh
git clone https://github.com/ericsukalac/touchmix-web-remote
cd touchmix-web-remote
python3 -m tmremote --demo
```

Open the address it prints, on that computer or on any phone or tablet on the
same Wi-Fi. `--demo` is a simulated TouchMix-16; nothing reaches a real mixer.
Without a clone, download `tmremote.pyz` from the
[latest release](https://github.com/ericsukalac/touchmix-web-remote/releases/latest)
and run `python3 tmremote.pyz --demo`.

## Screenshots

All taken with the simulator.

| | |
|---|---|
| ![Sends on faders](docs/screenshots/aux-mix.png) **Sends on faders.** Pick an aux or FX mix at the top and the faders become the sends to it. | ![Channel EQ](docs/screenshots/channel-eq.png) **Channel settings.** Tap a channel name for EQ, gate, compressor, de-esser, sends and groups. |
| ![Graphic EQ](docs/screenshots/graphic-eq.png) **Graphic EQ** on the main and aux outputs. | ![All sends of one channel](docs/screenshots/channel-sends.png) **Every send of one channel** on one page. |
| ![View only](docs/screenshots/view-only.png) **View only** until the mixer allows the new controller, with where to do that. | ![Connection details](docs/screenshots/connection.png) **Connection details,** tap the mixer name. Useful when asking for help. |

It also fits a phone held sideways:

![On a phone](docs/screenshots/phone.png)

## What it does

* **Main mix:** fader, mute, cue and pan for inputs 1–16, the stereo inputs,
  2-track playback, the FX returns, the aux masters and the DCAs, plus the
  mute groups and the 2-track record level. Main fader and mute stay on the
  right.
* **The mixer's own strip lights:** 48 (phantom power), G (gate in), C
  (compressor in) and PB (the channel plays a recorded track) on the inputs,
  L (limiter in) and AF (anti-feedback filters in) on the outputs. Playback
  and anti-feedback are shown only: the page cannot switch them.
* **Aux and FX mixes (sends on faders):** pick Aux 1–6, 7/8, 9/10 or FX 1–4 at
  the top and the faders become the sends to that mix, in blue, with the send
  mutes. The master on the right is that aux. Only what is sent to that mix
  has a strip there: an aux mix has no aux masters, DCAs or mute groups in
  it, and an FX mix no FX returns either. On the mixer such a fader bank
  keeps its place in the strip at the top: QSC's manual has the small
  faders of the aux channels missing from it while an aux mix is selected,
  as "not available to the selected Aux Mix", and the TouchMix-30 Pro
  greying out its Aux Out and DCA banks in the aux overview. Here their
  buttons in the bottom bar stay, dimmed, and a tap on one says that those
  strips are on **Main** (since 0.1.12; before, the buttons went away,
  which looked as if the strips were lost).
* **Channel settings:** tap a channel name for digital trim, polarity, delay,
  low/high cut, the EQ, gate, compressor, de-esser, every send, and DCA and
  mute-group assignment. Outputs have output gain, delay, low/high cut, EQ,
  limiter and the graphic EQ.
* **Phantom power (48 V)** for inputs 1–16, in the channel's settings under
  "Microphone". It takes two taps: the first only asks ("Tap again: 48 V
  on"), and the question goes away after four seconds. New in 0.1.6, and
  it works on the one real mixer it has been tried on. Before the first use
  see [First run with the real mixer](#first-run-with-the-real-mixer).
* **Level meters:** a bar beside the fader of inputs 1–16, and two for Main
  left and right. An input's meter shows the signal coming in, before its
  fader and mute, so it is the same in the main mix and in every aux mix;
  Main's is after its fader and mute. The bars are made like the mixer's own
  meter and light as it does: 48 segments, green up to the meter's 0 mark
  (the white line), yellow above it, and the whole bar red while the top
  segment is lit, which is clipping. Small lines beside a bar mark every
  10 dB from the 0 mark. The channel's settings page has the level as a
  number, in decibels from the meter's 0 mark: the meter spans 50 dB, as
  measured on a real mixer, from about -38 to about +11. On that mixer the
  bars closely track the ones in QSC's app, on all sixteen inputs and on
  Main. `--no-meters` leaves the meters out.
* **Meters for the other channels, as a trial:** started with
  `--more-meters`, the bridge also asks the mixer for the levels of the
  stereo inputs, 2-track playback and record, the FX returns and the aux
  outputs, and their strips get a meter and a clip light, two bars where
  the channel is stereo. New in 0.1.11 and off unless asked for: the
  requests follow from how the mixer numbers its channels, and only the one
  for playback is a request QSC's app is known to send. In a first trial on
  a real mixer the bars looked right on everything that was tried; that
  trial is not finished and its log has not been read yet, so it stays a
  trial. A request the mixer does not answer is dropped for the rest of the
  run, and the log says what came back. Use it
  the first time [with the amplifiers off](#first-run-with-the-real-mixer).
* **Clip lights:** above each meter, a light that goes red when the channel
  clips and stays red until it is cleared: tap the light for one channel,
  or **Clear clip** for all. The buttons of the bottom bar turn red while a
  channel they lead to has its light on, so a clip on a channel that is
  off the screen is not missed. The lights are this remote's own. They are
  kept by the bridge, so every open page shows the same ones, and clearing
  them sends nothing to the mixer: the clip indicators on the mixer and in
  QSC's app are cleared there. That is how the mixer has it: it tells its
  remotes what is clipping while it clips and nothing when Clear Clip is
  pressed, so each device keeps its own lights. On a real mixer the lights
  came on with the mixer's own, on inputs and on Main, and a light cleared
  on the page stayed out.
* **A panel beside the Main fader** (not on a phone held upright): the
  fader or pan slider touched last is the selected one. It turns white and
  its strip gets a white edge. **▲** and **▼** move a selected fader by
  1 dB a tap, or by 0.1 dB with **Fine** on. For a selected pan slider the
  arrows turn to **▶** and **◀** and move it by 5 a tap, or by 1 with
  **Fine**. **FX Mute** is the mixer's FX mute group. **Clear cue** switches
  off every cue that is on. **Clear clip** puts out the clip lights. On a
  real mixer the arrows, on faders and on pan, FX Mute and Clear cue do
  what they say.
* **Stays in step with the mixer:** changes made on the mixer's own screen or
  by another device show up within a moment. Several browsers can be open at
  once.
* **Reconnects on its own** when the Wi-Fi drops or the mixer restarts, and
  reloads everything from the mixer when it does.

Not there yet: scene recall, the FX engines' own settings (reverb time and
so on), recording transport and arming, renaming channels. See
[What is not known yet](#what-is-not-known-yet).

## First run with the real mixer

Do this with the amplifiers off or the outputs unplugged the first time. A
wrong assumption about the mixer could set a level you did not intend.

For the meters of inputs 9–16 the bridge asks the mixer a question that
versions before 0.1.8 did not ask. It changes nothing on the mixer, and a
real TouchMix-16 answers it, for this program and for Touchmix-Revive. If a
mixer does not answer it, the bridge stops asking and says so in the
Connection panel; `--no-meters` never asks. With `--more-meters` it asks
more such questions, for the levels of the other channels. They change
nothing on the mixer either, but no real mixer has been asked them yet, so
the first run with that switch belongs here too: amplifiers off, and a
look at the log afterwards.

1. **Put the device that runs the bridge and the mixer on the same network.**
   Either join the mixer's own Wi-Fi (the mixer is then 192.168.1.1), or set
   the mixer to join your Wi-Fi in its network settings.
2. **Look for it:** `python3 -m tmremote --discover` should list the mixer.
   Where the usual question to the whole network gets no answer (always so
   on an iPad), it asks each address of your network in turn, which takes a
   few seconds. If it finds nothing but you know the mixer's address, add
   it: `python3 -m tmremote --discover --host 192.168.1.1`. Nothing is
   changed on the mixer by this.
3. **Start the bridge:** `python3 -m tmremote` (add the same `--host` if you
   needed it), then open the printed address on the iPad. On the iPad itself
   it is `python3 tmremote.pyz --ipad`.
4. **Allow the controller on the mixer.** The mixer gives a device it has not
   seen before no rights: the page shows the mixer's settings but says "View
   only". On the mixer, press Menu, then Remote Control, then Devices; select
   the name the bridge printed (`WebRemote…`) and switch on its access. Then
   tap **Check again** on the page. (The menu names are from QSC's support
   pages and may differ a little between firmware versions.) What a device
   is called, and how it keeps its name, is under
   [The name on the mixer](#the-name-on-the-mixer).
5. **Check a few things against the mixer's own screen** before trusting it:
   move a fader here and watch it there, and the other way round; a mute; an
   aux send; an EQ band.
6. **Phantom power, the first time:** try it on a channel with nothing
   plugged in, and watch the mixer's own 48 V button follow. (It does on
   the one mixer this has been tried on.) As at the mixer itself:
   it puts 48 V on that input, which some microphones (ribbon microphones
   above all) and other gear do not take well, and switching it either way
   with the channel open makes a loud pop. Mute the channel first.

If something is off, tap the mixer name at the top left and take a screenshot
of the Connection panel. For a closer look, start the bridge with
`--dump-config mixer.xml`: that file shows exactly what the mixer calls each
control, which is what the bridge goes by. The passwords and serial number in
it are blanked out, but look it over before you post it anywhere.

## On the iPad itself

[a-Shell](https://apps.apple.com/us/app/a-shell/id1473805438) is a free
terminal app for iPad that includes Python. The bridge runs inside it and
shows the page in a-Shell's own built-in browser, so the iPad and the mixer
are all that is needed. Step by step: **[docs/ipad.md](docs/ipad.md)**.

Tried on a real iPad so far: the demo, which opens and works. The list below
is how it is built to behave; not all of it has been seen there yet.

What to expect:

* **a-Shell has to stay on screen.** iOS freezes an app that is in the
  background or behind the lock screen, and the mixer connection goes with
  it. Coming back, the bridge reconnects and reloads everything from the
  mixer by itself (seen on the iPad: within three seconds, after two minutes
  away). Set Auto-Lock to Never while mixing (Settings → Display &
  Brightness).
* **It looks for the mixer itself** (new in 0.1.11; on a real iPad, on a
  home network, it found the mixer in a second or two). An iPad app is not
  allowed to ask the whole network at once where
  the mixer is, so the bridge asks each address of the iPad's own network
  in turn: one small question each, the one a mixer answers with its
  control port. That takes a few seconds, and is repeated at growing
  intervals for as long as no mixer answers. The first time, iOS may ask
  whether a-Shell may find devices on the local network: allow it. If the
  mixer is not found, give its address with `--host`: the bridge then asks
  the mixer alone, which a real TouchMix-16 answers at once, and if that
  gets no answer it tries the mixer's ports one by one, which can take a
  few minutes; the page shows how far it is.
* **Each iPad has its own name on the mixer** (new in 0.1.11, and a real
  mixer accepts it). See [The name on the mixer](#the-name-on-the-mixer).
* **The page covers a-Shell's command line, and the keyboard there still
  works** (new in 0.1.4, untried on the iPad). Back at the command line with
  the bridge still running, press Return and the mixer page comes back. To
  stop the bridge, type `q` there and press Return. Closing a-Shell stops
  it too.
* **Do not count on Ctrl-C.** With 0.1.3 it did nothing at all on the iPad.
  With 0.1.0 it cut Python short, and in a-Shell, where a command is a
  thread inside the app, that kept the next one from starting until the app
  had been closed (seen on the iPad, as "Fatal Python error … failed to read
  thread state").
* This depends on a-Shell staying in the App Store. If it ever goes away,
  the same file runs unchanged on a Raspberry Pi or a laptop.

## On another computer

Any computer on the mixer's network can run the bridge instead, and then any
number of iPads and phones just open the page in Safari. Share → **Add to Home
Screen** makes it open full screen like an app. Nothing is installed on the
iPad, and it keeps working while the iPad does other things.

A Raspberry Pi in the mixer case is the obvious always-on choice. Copy this
folder to it and add a service:

```ini
# /etc/systemd/system/tmremote.service
[Unit]
Description=TouchMix web remote
After=network-online.target
Wants=network-online.target

[Service]
User=pi
WorkingDirectory=/home/pi/touchmix-web-remote
ExecStart=/usr/bin/python3 -m tmremote --name WebRemotePi
Restart=always

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl enable --now tmremote
```

The iPad then opens `http://<name of the Pi>.local:8080/`.

Keep `--name` the same from then on: the mixer stores the access you granted
under that name. Use letters and digits only; QSC warns that punctuation in a
device name causes errors on the mixer.

## The name on the mixer

The mixer keeps what each remote device may change under the device's name
(Menu, Remote Control, Devices). Two devices with one name share one set of
rights, and a device whose name changes starts again with none. The bridge
prints its name when it starts, and the Connection panel shows it.

* **On a computer** the name is `WebRemote` plus the computer's own name,
  as it always was: a Raspberry Pi called `stagepi` is `WebRemoteStagepi`.
  That is the bridge's name, whoever opens its page: every browser that
  uses that computer's page acts under it and has its rights. For people
  with different rights see [Things to know](#things-to-know).
* **On an iPad** a program cannot see the iPad's name: inside a-Shell every
  iPad is called "localhost", so up to 0.1.10 every iPad was
  `WebRemoteLocalhost` and they all shared one entry on the mixer. Since
  0.1.11 an iPad gets a name of its own the first time the bridge runs
  there, `WebRemoteiPad` and four letters or digits, for example
  `WebRemoteiPadC7AM`. It is kept in the file `tmremote-name.txt` beside
  the program and used from then on. The four characters come from the
  folder iOS gives a-Shell on that one iPad, so the same iPad gets the same
  name again if the file is lost; they say nothing else about the iPad.
* **`--name NAME`** picks the name. With `--ipad`, or when running the
  single file `tmremote.pyz`, it is kept in that same file, so it is needed
  once only. Delete the file to go back to the name the bridge would choose.
* **Coming from 0.1.10 or earlier on an iPad:** the new name is new to the
  mixer, so the page says "View only" until that name is allowed on the
  mixer. To keep the old name and the rights it has, start once with
  `--name WebRemoteLocalhost`.
* The simulator (`--demo`) keeps no name.

## Options

```
python3 -m tmremote [--host IP[:PORT]] [--http-port N] [--bind ADDR] [--name NAME]
                    [--ipad] [--demo] [--discover] [--dump-config FILE]
                    [--no-meters] [--more-meters] [--log FILE] [-v]
```

`python3 tmremote.pyz` takes the same options. Build that file yourself with
`python3 tools/build_pyz.py`.

| Option | What it does |
|--------|--------------|
| `--host IP[:PORT]` | The mixer's address, when it is not found by itself. Without it the bridge asks the whole network and then, one by one, each address of the network it is on |
| `--ipad` | For running inside a-Shell on the iPad: serve only the iPad itself, open the page in a-Shell's browser, keep a log and this iPad's name beside the program. When no mixer is found and the iPad may be on the mixer's own Wi-Fi, the mixer is looked for at 192.168.1.1. While it runs, Return typed in a-Shell shows the page again, and `q` and Return stops it |
| `--demo` | A simulated TouchMix-16 instead of a real one |
| `--discover` | Look for mixers, print what was found, and stop |
| `--name NAME` | The name this controller has on the mixer. Default: `WebRemote` plus the computer's name, or on an iPad a name made for that iPad. See [The name on the mixer](#the-name-on-the-mixer) |
| `--http-port N`, `--bind ADDR` | Where the web page is served (default port 8080, all interfaces) |
| `--dump-config FILE` | Save the mixer's settings file, passwords blanked, for troubleshooting |
| `--no-meters` | No level meters, and nothing asked of the mixer beyond what versions before 0.1.8 asked |
| `--more-meters` | A trial: also ask the mixer for the levels of the stereo inputs, 2-track playback and record, the FX returns and the aux outputs. No real mixer has been asked this yet; use it with the amplifiers off the first time. Without the switch nothing more is asked than 0.1.10 asked |
| `--log FILE` | Write a detailed log. With `--ipad` this is on by default, as `tmremote.log` beside the program. Changes to controls are summed up every two seconds, by control number and final value; what comes from the mixer is given as it came. When the mixer reports a parameter the page does not use, the log has its number, its name in the mixer's settings and its values. While there is signal, a line every 30 seconds has the highest level of each metered channel since the line before. When the mixer names what has clipped, the log has each change of that list and when the lists stop; a message of a kind the page does not use is noted with its kind, size and numbers, never its text |
| `-v` | More logging |

`http://<bridge>:8080/api/debug` shows the link's counters and, under
`meters`, the levels as the mixer sends them (`levels`: places on its meter,
from 0 to 1), whether inputs 9–16 are asked for, how many of the mixer's replies could not be read,
the last reply byte for byte, which clip lights are on, and the last list
of clipped channels the mixer sent. With `--more-meters` it also has each
of the extra requests: which channels, how often sent and answered, and
any channel whose answer was no level. The same text is in the page's
Connection panel. It is what to send when a meter looks wrong.

## Things to know

* **Everyone who can open the page can move the faders.** The mixer sees the
  bridge as one device, so its per-device access settings apply to the bridge
  as a whole, not to each iPad. Keep the Wi-Fi password private. To give a
  musician their own monitor mix only, run a second bridge with a different
  `--name` and `--http-port`, and allow that name only its aux on the mixer.
  With `--ipad` the page is served to the iPad itself and nobody else.
* **The mixer sends its Wi-Fi and security passwords to every app that
  connects**, in its settings file. The bridge reads that file and never
  passes those fields on to the page or writes them to disk.
* **Changes are sent in small pieces.** One oversized message has been seen
  to reboot a real mixer, so the bridge never sends more than 16 values at
  once, and merges rapid moves of the same fader.
* **Only controls with a known scale can be changed.** The mixer's wire
  values run from 0 to 1; what 0.5 means differs per control and had to be
  measured. Anything unmeasured (compressor mode, EQ band type, the FX
  engines) is left alone. The playback source is followed for its light and
  never written.

## What is not known yet

QSC publishes nothing about the protocol, and this project has had little
time on real hardware.

Known so far:

* **On a real iPad, the demo works.** Version 0.1.2, inside a-Shell, December
  2026: the page opens by itself in a-Shell's browser and connects to the
  simulated mixer. Versions 0.1.0 and 0.1.1 could not connect there; the
  [release notes](https://github.com/ericsukalac/touchmix-web-remote/releases)
  and [Inside a-Shell](#inside-a-shell) say why.
* **A real TouchMix-16 is quiet where most devices say no.** The first try
  with a real mixer (version 0.1.2 on the iPad, the mixer on a home network)
  ended at "nothing answers": the mixer answered a ping, but the two ports
  the bridge tried gave no answer at all, and 0.1.2 took that to mean nothing
  was there. Since 0.1.3 the bridge asks the mixer for its port, and
  otherwise searches all of its ports whether they answer or not.
* **It connects to a real TouchMix-16.** Version 0.1.3 on the iPad, the mixer
  on a home network and its address given with `--host`: the bridge found
  the mixer at once, loaded its settings, and the faders track the mixer
  (first report, December 2026). Nothing more than that has been checked.
* **The mixer says where its control port is when asked directly.** The log
  of that first connection has the answer less than half a second after the
  start, so no search was needed. The port was 51686 that day, the third
  different one seen.
* **It picks up again after the iPad was away.** In the same log a-Shell
  stood still for two minutes. Within three seconds of coming back, the
  bridge had reconnected and reloaded the mixer's settings.
* **The simulator is the size of the real thing.** With 0.1.3 the real mixer
  reported firmware 3.0.9551, 49 channels and 2356 controls, and the
  simulator, written from Touchmix-Revive's notes on that firmware, gave the
  same numbers. (0.1.5 counts 50 and 2427 on both: the 2-track record strip
  and the switches added below. 0.1.6 counts 2443: phantom power on the
  sixteen inputs.)
* **A real mixer's settings file holds no surprises.** A file saved with
  `--dump-config` from that TouchMix-16 (5694 parameters in 71 blocks) goes
  through the bridge without one control left out. Every name the page looks
  for is there, with the type code the simulator gives it. Every stored value
  lies inside the range the page assumes for that control. Every aux send is
  followed by its mute, as Touchmix-Revive's notes say, the two mislabelled
  ones included. What a stored value cannot show is whether a range is right
  at its ends, or how the mixer sounds: that still takes a hand on the control.
* **A filter has one switch that matters.** Each low cut, high cut and
  high-pass block in that file has two, `FxEnbl` and `BndEnbl`. `FxEnbl` is
  on in every filter of every channel, also where the filter cannot be in
  effect (a 120 Hz low cut on Main). `BndEnbl` is the one that differs: on
  for the low cut of ten of the sixteen inputs and for the high cut of one
  aux output, off everywhere else. So since 0.1.5 the page has one switch
  per filter, "Filter on", which is `BndEnbl`, and leaves `FxEnbl` alone.
  Outputs, FX returns and 2-track playback had a filter frequency and no
  switch at all before; they have one now, and "Band on" for each of their
  EQ bands.
* **First notes from going through it against the mixer** (0.1.4, on the
  iPad): the 2-track record fader was missing, the strips showed the pan
  position but could not change it, and the lights of the mixer's own strips
  were missing. All three are in 0.1.5.
* **Two of the lights are confirmed** (0.1.5 on the iPad, held against QSC's
  own app on the same mixer): the PB lights are on the right channels, and
  the 48 light came on when phantom power was switched on for one channel
  in QSC's app. So `Control > Phantom` is the right parameter and it reports
  as a switch. That was the condition for letting the page switch it, which
  0.1.6 does, behind a second tap. Tried since on the real mixer: switching
  phantom power from the page works as expected.
* **The pan sliders work, and so do the G and C lights and the 2-Trk Rec
  strip** (reported from the iPad with the real mixer, after 0.1.5). The L
  light on Main works too.
* **An AF light was asked for,** for anti-feedback on the Main strip, as the
  mixer has it. It is there since 0.1.7, on Main and Aux 1–6 (the stereo
  auxes have no anti-feedback filters). What it follows began as a reading:
  QSC's manual calls AF "the Anti-feedback Filter is engaged", the screen
  of those filters has one "Filters In/Out" button, and the settings have
  one switch for the whole block, `Anti FB > FxEnbl`. The settings file
  could not settle it, because that switch is on in Main and in all six
  auxes there. The mixer did: with 0.1.7 on the iPad, the AF light follows
  the mixer's anti-feedback setting on Main and on the auxes (which auxes
  was not noted).
* **"Filter on" is the mixer's Low Cut and High Cut button.** Switched on
  this page, the low and high cut change in QSC's app on the same mixer,
  and the other way round. So the reading of the settings file above was
  right: `BndEnbl` is the filter's switch.
* **The mixer's poll replies are meter levels, and the page read them two
  bytes off** (0.1.7 on the iPad, a signal put into inputs 1–8 one at a
  time). The numbers in the Connection panel moved in the place that
  belongs to the input with the signal, so the order was plain, but they
  were mostly zero and now and then absurd, such as -6.9e+28. That is what
  a level looks like when its two halves are taken for parts of two
  different numbers. Touchmix-Revive has since worked the reply out on its
  own mixer: after the sequence number comes a 16-bit size, then Main left
  and right, then one level for each input asked for. With that layout the
  numbers from the iPad fall into place: the odd values are the lower half
  of one input's level, in the right position for that input. Version 0.1.8
  reads the reply this way and shows meters. Inputs 9–16 showed nothing
  because the request only ever named inputs 1–8; 0.1.8 asks for both
  halves in turn. With the signal on input 5 at full level, the panel
  showed a reply with no numbers at all, repeatably. Under 0.1.8 the same
  test showed nothing odd; why 0.1.7 saw it is not known. Since 0.1.8 the
  bridge keeps the size of every reply and the last one it could not read.
* **A level is a place on the mixer's meter, not an amplitude** (0.1.8 on
  the iPad with the real mixer, a steady signal raised step by step). The
  meters followed the signal on all sixteen inputs and on Main left and
  right. But 0.1.8 took the levels for amplitudes and showed them in dBFS,
  and against the mixer's own meter that made no sense: the page read -40
  when the meter lit its first segment, -2.2 at the meter's 0 mark, -0.2 at
  its last yellow segment and 0 when it showed clipping. Taken as they
  come, those levels are 0.010, 0.776, 0.977 and 1.0: how far up the meter
  the signal stands. A picture of QSC's app at the third of them shows a
  meter of 48 segments with 47 lit: 37 green ones up to the 0 mark, then
  yellow ones. Lighting the nearest whole number of 48 segments gives 37,
  47 and 48 for the last three readings, and the first is at the step from
  none to one. Since 0.1.9 the page draws its bars that way, and on the
  iPad those bars closely track the ones in QSC's app.
* **The meter is linear in decibels: 2 % of its height to a decibel**
  (0.1.9 on the iPad, the mixer's Main fader held against Main's number on
  the page). The fader at +10, +5, 0, -10, -20 and -30 put the level at
  96.6, 86.8, 76.6, 56.6, 36.6 and 16.6 % of the meter, and at -40 at
  nothing. That is a straight line, 20 % for every 10 dB, so the whole
  meter spans 50 dB, from about 38.5 below its 0 mark to about 11.5 above.
  Since 0.1.10 the page gives levels in decibels from the 0 mark. Where
  exactly the 0 mark sits is known to about half a decibel: an earlier
  reading had it at 77.6 %, this one at 76.6, and the 37th of 48 segments
  ends at 77.1.
* **The mixer says by itself what has clipped** (the log of 0.1.9 on the
  iPad, input 1 driven into clipping). Besides its answers to the polls,
  the mixer sent messages of the same kind that no poll had asked for,
  numbered `0x99999999`, about 80 ms apart. Each is a list of four-byte
  entries, and input 1 is in it the way a poll names it, with `ff` in
  front. Since 0.1.10 an input named there gets its clip
  light, which catches a clip that falls between two looks at the levels.
  0.1.10 logs every change of the list, when the lists stop, and messages
  of kinds the page does not use (never their text). One more message with
  no poll behind it, numbered `0xaaaaaaaa` and all zeroes, comes at the
  start of a session. See [the protocol notes](docs/protocol.md).
* **The clip lights and the panel beside Main work on the real mixer**
  (0.1.10 on the iPad). The clip lights came on with the mixer's own, on
  the inputs and on Main, and a light cleared on the page stayed out. The
  arrows move the selected fader by 1 dB, and by 0.1 dB with Fine. FX Mute
  follows the mixer's both ways. Clear cue clears the cues the mixer shows.
* **The mixer names what clips only while it clips, and says nothing on
  Clear Clip** (the log of that session, Main driven into clipping). The
  list came 19 times in a second and a half, naming Main twice, once for
  each side. Then nothing at all for the remaining half minute of the
  session, with the mixer's own indicator still lit and later cleared. So
  there is nothing for a remote to hear when Clear Clip is pressed, and
  nothing it needs to send: each device keeps its own clip lights, the
  mixer and QSC's app included. In the same session an input's level
  reached the top of its meter and the list named only Main, so the page
  goes on lighting a clip light by the level as well.
* **The mixer names its channels by the numbers in its settings file.**
  Main in that list is `ff 00 03 00`, and the settings file has Main as
  block Type 3, Instance 0. An input is Type 1 and its Instance counts from
  0, which is how a poll asks for its level and how the list names it. The
  entries with a 2 in third place, which nobody could read before, are the
  aux outputs, Type 2. And the one request of QSC's app that nobody had
  decoded carries Type 15, Instance 0: 2-track playback. From that follows
  how the levels of every other channel would be asked for, which is what
  `--more-meters` tries (0.1.11).
* **What 0.1.11 brought works on the real mixer, as far as it has been
  tried** (0.1.11 on the iPad, as reported; no log of it has been read).
  Started without an address, the bridge found the mixer on a home network
  in one to two seconds. The mixer took the iPad's new name. The arrows
  move a selected pan slider, and the white marking of the selected control
  is easy to see. With `--more-meters` the bars of the other channels
  looked right on everything tried so far; that trial goes on. One thing
  noted there, on the mixer and on the page alike: a meter is in its top
  range for a while before the clip light comes on, which takes a little
  more level. How much more has not been measured.
* **The FX, Aux and DCA buttons of the bottom bar were reported missing**
  (0.1.11). They are not there in an aux or FX mix, in any version: the
  page shows such a mix as the sends to it, and the FX returns (in an FX
  mix), the aux masters and the DCAs have none. Held against the settings
  file of that mixer, 0.1.10 and 0.1.11 give the same six buttons on Main,
  four in an aux mix and three in an FX mix, so nothing had changed, but a
  button that goes away looks like a fault. Since 0.1.12 those buttons
  stay, dimmed, and say where their strips are. Whether that was what was
  seen is not confirmed.
* **`--dump-config` left one device name in the file:** the name of the
  device that last used the mixer's analyser, which sits outside the blocks
  that were blanked. The passwords, network names and serial number were all
  blanked. Since 0.1.5 anything named after a device is blanked too.
* **The log listens for what the page does not use** (0.1.5, untried with a
  real mixer). The mixer reports changes to all of its parameters, and the
  bridge used to drop the ones the page has no control for. It now writes
  them to the log, with the parameter's name from the mixer's settings and
  the values as they came: `heard from the mixer, not used by the page:
  1234 In 1 > Comp > Mode = 0 -> 1`. A parameter that never stops changing
  is named in 30 such lines per session and then left out. Values of the
  security and device-access blocks, and of anything named like a password,
  are never written.
* **Ctrl-C does nothing in a-Shell** with 0.1.3 (reported from the iPad),
  and there was no way back to the mixer page from a-Shell's command line.
  Version 0.1.4 answers both with keys typed there; see
  [Inside a-Shell](#inside-a-shell).
* **The tests pass on Python 3.13,** the version a-Shell has, on Linux,
  against the simulator. Up to 0.1.4 every release was also run on 3.8 to
  3.14. For 0.1.5 that was done before its last addition (the log of what
  the mixer reports); the finished version was run on 3.13 only.

Open points, roughly in order of how much they matter:

| Question | How to settle it |
|----------|------------------|
| Which controls match the real mixer? Faders, pan, the filter switches, phantom power and the strip lights are reported to work; mutes, sends, EQ, dynamics, groups and the output settings have not been compared | Go through them against the mixer's own screen, in both directions, and note what differs. A file from `--dump-config` shows what the mixer calls each control |
| The L light on the aux outputs has not been reported on (on Main it works) | Switch the limiter of an aux in and out on the mixer and watch the L on that strip |
| On the iPad with 0.1.4: at a-Shell's command line, does Return bring the mixer page back? Does `q` and Return stop the bridge, and can it then be started again without closing a-Shell? Does Ctrl-C do anything now? | Try each during the demo; `tmremote.log` records how a stop came about |
| On the iPad, does starting it from a Shortcut work as the guide describes? | The steps in the [iPad guide](docs/ipad.md#starting-it-with-one-tap) |
| When does the mixer's control port change? It has been seen on 42217, 54596 and 51686 | Note the port in the Connection panel over a few power cycles |
| "Filter on" was checked on the real mixer without a note of which channels. It is the same parameter by name on inputs, outputs, FX returns and 2-track playback, so one of each kind would settle it | On an aux output, an FX return and 2-Trk PB: tap a channel's name, then **EQ**, switch "Filter on" in the "Low cut" card and watch the Low Cut button on the mixer's EQ screen, and the other way round |
| FX returns: the settings file stores Width 0 for all four, where the stereo inputs store 100 | See what the mixer shows for an FX return, and what the page's Width slider does there |
| Does the mixer echo a change back to the device that sent it, and pass it on to other devices unchanged? | Watch the Connection panel while moving things |
| `--more-meters` (0.1.11): a first trial on a real mixer went well, without a log. Which of the stereo inputs, 2-track playback and record, the FX returns and the aux outputs does the mixer answer for? Do those bars follow the ones in QSC's app, and are left and right the right way round? | With the amplifiers off: start with `--more-meters`, put a signal through a stereo input, an FX return and an aux, panned to one side where that can be done, compare with QSC's app, then stop the remote and send `tmremote.log`. The log says which requests were answered and has the first raw answer to each |
| Finding the mixer with no address given (0.1.11) works on an iPad on a home network, in a second or two. Does it on the mixer's own Wi-Fi? Does iOS ask for access to the local network? | Start without `--host` and watch the page; `tmremote.log` has what was asked and what answered |
| The name an iPad gets (0.1.11) is accepted by the mixer. Is it the same after a-Shell is closed and opened again, and does the mixer keep the rights given to it? | Note the name the bridge prints on two days |
| The arrows on a pan slider (0.1.11) work. Do ▶ and ◀ move the mixer's pan by exactly 5, and by 1 with Fine? | Against the mixer's own screen |
| How far above the start of a meter's top range does the clip light come on, on the mixer and on the page? On the page the bar turns red and the light comes on at the same reading, the meter's last segment | Raise a steady tone slowly on one input and note the level where each changes; `tmremote.log` has the readings |
| The bottom bar in an aux or FX mix (0.1.12): are the dimmed FX, Aux and DCA buttons and their note clear enough? Was an aux or FX mix on the screen when those buttons were missed in 0.1.11? | Pick an FX mix at the top and tap the dimmed buttons |
| What does a TouchMix-16 itself show in its Aux and DCA fader banks while an aux mix is selected? The manual says the aux channels are not available there and is silent on the DCAs of this model | On the mixer: select Aux 1 at the left, then the Aux Masters and DCA Groups banks |
| Meters: the reply with nothing in it, seen with input 5 at full level under 0.1.7 and not under 0.1.8 | If a meter ever stops or looks wrong: the `meters` part of the Connection panel, or `tmremote.log` |
| Things the page only shows or leaves out (the playback source, compressor mode, EQ band type, record arm) | Since 0.1.5 the log records what the mixer reports for every parameter, used by the page or not, as it came. So: do the thing on the mixer's own screen or in QSC's app with the remote running, and send `tmremote.log`. Phantom power went this way: first the light was seen to follow, then the switch was added, and the switch works |
| Scene recall, FX settings, transport | The same way for a start: do each on the mixer and see what the log heard. Otherwise a capture of the official app doing each |
| TouchMix-8 | Should work as is (the layout comes from the mixer), untested |

## How it works

[docs/protocol.md](docs/protocol.md) describes the mixer's protocol as this
project understands it.

* `tmremote/protocol.py`: the wire format (message framing, hello, parameter
  changes, file transfer, the poll for meter levels).
* `tmremote/discover.py`: finds the mixer by mDNS (`_ds2inet._tcp`), or,
  where that is not allowed, by connecting and waiting for its greeting. Its
  port is not fixed.
* `tmremote/link.py`: the session with the mixer and the state shared with
  the browsers.
* `tmremote/model.py`: reads the mixer's config file, which lists every
  parameter with its name, wire ID and value, and builds the UI layout from
  it. No IDs are hard-coded.
* `tmremote/curves.py`: the scale of each control (fader law, EQ ranges, …).
* `tmremote/server.py`: the web server. Browsers get changes as server-sent
  events and send theirs with a POST.
* `tmremote/runner.py`: the main loop. Notices when the device was asleep,
  reads what is typed in the terminal, and stops everything in one piece.
* `tmremote/web/`: the page itself, plain HTML, CSS and JavaScript.
* `tmremote/demo.py`: the simulated mixer.
* `tools/build_pyz.py`: packs it all into the one file `dist/tmremote.pyz`.

Tests: `python3 -m unittest discover -s tests`

Run them on Python 3.13 as well before a release: that is the version a-Shell
ships, and it is the one the iPad uses whatever is installed on your computer.
(Version 0.1.1 passed on 3.14 and could not connect on 3.13.) With
[uv](https://docs.astral.sh/uv/):
`uv run --no-project --python 3.13 python -m unittest discover -s tests`

### Inside a-Shell

What running there turned out to need. "Seen" means on a real iPad; "source"
means read in the source of [a-Shell](https://github.com/holzschu/a-shell)
and its [ios_system](https://github.com/holzschu/ios_system), not yet seen.

* **Python there is 3.13** (seen), whatever your computer has. Versions 0.1.0
  and 0.1.1 had a class built on `threading.Thread` with a method named
  `_handle`, a name Python 3.13 uses for itself inside that class; every
  session with the mixer ended in a `TypeError` (seen, with 0.1.1). No class
  here builds on `Thread` any more, and a test keeps it that way.
* **A command is a thread inside the app, not a process** (source). When one
  is cut short, Python stays initialised and its other threads keep running.
  The next `python3` then stops with `Fatal Python error:
  pyinit_core_reconfigure: failed to read thread state` (seen, with 0.1.0)
  until the app is closed. So `runner.py` stops and joins every thread on the
  way out, and a watchdog thread does the same if the main loop disappears.
* **Ctrl-C cancels the command's thread** (source). Python's
  `KeyboardInterrupt` never gets its turn. The bridge asks not to be
  cancelled (`pthread_setcancelstate`; accepted, seen in the log). The
  source suggests the interrupt would then arrive the usual way. It did
  not: Ctrl-C had no effect at all (seen, with 0.1.3), and why is not known.
  Since 0.1.4 the bridge also has Python write the signal to a pipe
  (`signal.set_wakeup_fd`) and looks there from its main loop, and the log
  records which of the two, if either, noticed a Ctrl-C. Untried on the
  iPad.
* **The page sits under a-Shell's own bar,** titled "a-Shell navigator"
  (seen). Its back arrow and its terminal button lead to the command line,
  and the command keeps running. From the command line the only ways back
  to the page are a globe button in the keyboard's toolbar, there once the
  browser has been used, and running `internalbrowser` again (source). The
  first report from the iPad was that there was no way back.
* **A line typed while a command runs goes to that command** when Return is
  pressed (source). Since 0.1.4 the bridge looks for such lines from its
  main loop: `q` stops it, and anything else, Return alone included, asks
  a-Shell to show the page again. No thread waits on the keyboard, because
  one that did could not be stopped and would take the first line typed to
  the next command. Untried on the iPad.
* **The built-in browser opens only when asked from the command's own
  thread** (source). Asked from another thread, as 0.1.0 did, the
  `internalbrowser` command reports success and does nothing. Asked from the
  main thread, the page opens (seen). The bridge also checks that the page
  was actually requested, and prints what to do if it was not.
* **iOS freezes the app in the background** and may reclaim its sockets
  meanwhile (Apple's Technical Note TN2277, "Networking and Multitasking").
  The bridge does not count on being told: the main loop notices the jump in
  the clock, reconnects to the mixer, and tests its own ports from outside,
  reopening them if nothing answers. The reconnection has been seen on the
  iPad, once; the reopening of ports has not been needed there yet.
* **An iPad app may not send multicast** without a special entitlement, so
  the usual mDNS question to the whole network goes nowhere there. The
  bridge sends the same question to the mixer's address alone, which is
  ordinary unicast UDP (checked against Avahi; a real TouchMix-16 answered
  it at once, seen from the iPad).
  Failing that, it connects to the mixer's ports until one greets like a
  TouchMix. The first version of that search assumed a closed port refuses
  the connection, and gave up on the real mixer, which stays silent (seen).
  It now asks for a ping reply to tell "silent" from "not there", searches
  an address given with `--host` whatever the ping says, waits out each
  silent port, and keeps to the 256 open files iOS gives an app.

## Credit

The reverse engineering is the work of
**[Touchmix-Revive](https://github.com/PupaboiFuccmin/Touchmix-Revive)** by
PupaboiFuccmin: the message framing, how the mixer is found, the rule that a
new device must be allowed on the mixer, the settings file, and the range and
curve of every control were all decoded there, from captures of the official
Android app against a TouchMix-16. Without those notes this project would
not exist. If you want a desktop control app rather than a web page, look
there first.

The code here was written separately from those notes; none of that
project's code is included.

TouchMix and QSC are trademarks of QSC, LLC. This project has no connection
with QSC, and QSC does not support it.

## License

[MIT](LICENSE). It covers the code in this repository only, not the
Touchmix-Revive project or its notes.
