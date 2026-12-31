# Running it on the iPad

This puts the whole remote on the iPad: no computer, no extra box. Open this
page on the iPad itself, so the commands can be copied and pasted.

> **How far this has been tried:** steps 1 to 3 work on a real iPad
> (December 2026). Step 4: with version 0.1.3, one real TouchMix-16 was found
> at once, its settings loaded, and the faders track the mixer. Since then
> the pan sliders, the 2-track record strip, the low-cut and high-cut
> switches, the phantom power switch and the strip lights for phantom
> power, gate, compressor, limiter, anti-feedback and playback have been
> checked against the mixer as well. The other
> controls have not been compared with it one by one yet, and a few things
> below are marked "untried", among them the keys for getting back to the
> mixer page and for stopping, new in 0.1.4. If a step does not behave as
> described, that is useful to know: see
> [When it does not work](#when-it-does-not-work).

## What you need

* The iPad, on the internet for the first two steps.
* The free app **a-Shell** from the App Store. It is a terminal: a screen
  where commands are typed. The remote runs inside it.
* Later, the mixer.

## 1. Install a-Shell

Get it here: [a-Shell on the App Store](https://apps.apple.com/us/app/a-shell/id1473805438).
It is the one called just "a-Shell", by Nicolas Holzschuch. Open it. It shows
a dark screen with a `$` and a blinking cursor.

## 2. Download the remote

Copy this line, tap in a-Shell, paste, and press return:

```sh
curl -LO https://github.com/ericsukalac/touchmix-web-remote/releases/latest/download/tmremote.pyz
```

It takes a second or two and prints a small progress table. The file is tiny
(under 60 KB). The same line, run again later, fetches the newest version;
`python3 tmremote.pyz --version` says which one you have.

## 3. Try it with the pretend mixer

No mixer is needed for this step. Paste this and press return:

```sh
python3 tmremote.pyz --demo --ipad
```

After a moment the screen should turn into a mixer with faders:

![The main mix](screenshots/main-mix.png)

Try it out. Nothing here reaches a real mixer. The thin bars beside the
faders are level meters; in this pretend mixer a pretend band is playing, so
they move. Now and then the pretend drummer hits the snare too hard: the
small light above its meter turns red and stays red, and so does the "1–8"
button at the bottom. Tap the light, or **Clear clip** at the right, to put
it out.

* Drag a fader up and down. Swipe sideways over the faders to see more
  channels.
* Drag the small slider under a channel's name sideways to pan it. It moves
  at half the speed of your finger and catches at the centre. (New in
  version 0.1.5.)
* Touch a fader or a pan slider and it becomes the selected one: it turns
  white, its strip gets a white edge, and the arrows at the right of the
  Main fader move it in small steps. (For pan: since version 0.1.11.)
* The small lights under that are the ones on the mixer's own strips: 48 for
  phantom power, G for the gate, C for the compressor, PB when the channel
  plays a recorded track. Main and the auxes have L for the limiter and AF
  for the anti-feedback filters. They only show; nothing happens when you
  tap them.
* Tap **MUTE** on a channel.
* Tap **Aux 1** at the top: the faders turn blue and become the sends to
  that monitor mix. Tap **Main** to go back. While an aux or FX mix is
  chosen, the **Aux** and **DCA** buttons at the bottom are dimmed (in an
  FX mix **FX** as well): those strips are not part of such a mix, as on
  the mixer, and they are all there again on **Main**. Tap a dimmed button
  and it says so. (Since version 0.1.12. Before that those buttons went
  away for as long as an aux or FX mix was chosen.)
* Tap a channel's name for its EQ, compressor and the rest.
* Phantom power is in there too, on the first page, under "Microphone". It
  takes two taps: after the first the button asks "Tap again: 48 V on".
  (New in version 0.1.6.)

If that all works, the iPad side is fine. This step has been run on a real
iPad.

### Getting back to the mixer page, and stopping

a-Shell shows the mixer page under a bar of its own, titled "a-Shell
navigator" (seen on a real iPad). At the left of that bar are an arrow and a
button with a small terminal screen on it. Either one takes you to a-Shell's
command line; the remote keeps running meanwhile. The two buttons at the
right reload the page and go forward again. (What the buttons do is taken
from a-Shell's own files.)

At the command line that bar is gone, and nothing on the screen leads back
to the page. These work there (new in version 0.1.4, and untried on a real
iPad):

* **Press Return,** and the mixer page comes back.
* **Type `q` and press Return** to stop the remote. a-Shell prints
  `Stopped.` and shows its `$` again.

a-Shell has a button of its own for the first: once the page has been shown,
a globe appears in the row of buttons above a-Shell's keyboard, left of the
arrows, and tapping it brings the page back. That is what a-Shell's own files
say; it is untried here, and works with any version of the remote.

Closing a-Shell stops it too, and is the way to start over whenever something
looks stuck: swipe up from the bottom edge to see the open apps and flick
a-Shell away.

Do not count on Ctrl-C. With version 0.1.3 it did nothing on a real iPad.
With the first version it left Python half-running, and the next start then
failed with "Fatal Python error" until a-Shell had been closed.

If the mixer page does not appear and a-Shell instead prints an address like
`http://127.0.0.1:8080/`, open Safari next to a-Shell in Split View and type
that address there. a-Shell must stay visible, or iOS stops it.

## 4. With the real mixer

**The first time, turn the amplifiers off or unplug the mixer's outputs.**
This has only just started to be used with a real mixer, and a mistake in it
could set a level nobody intended.

1. Connect the iPad to the same Wi-Fi the official app used: in most setups
   that is the mixer's own Wi-Fi network (Settings → Wi-Fi on the iPad).
2. Open a-Shell and run:

   ```sh
   python3 tmremote.pyz --ipad
   ```

   Since version 0.1.11 that is all, on the mixer's own Wi-Fi and on a home
   or venue network the mixer has joined: the remote looks for the mixer
   among the addresses of the network the iPad is on. (On a real iPad, on
   a home network, that took a second or two.) If it does not find the mixer, add the mixer's
   address, which the mixer shows in its network settings (yours in place
   of `192.168.0.50`):

   ```sh
   python3 tmremote.pyz --ipad --host 192.168.0.50
   ```

3. The iPad asks whether a-Shell may find and connect to devices on your
   local network. Choose **Allow**. (If it was refused by accident: Settings →
   Privacy & Security → Local Network, switch a-Shell on.)
4. The page first says it is looking for the mixer, and that it is asking
   the other addresses of the network. Normally that takes a few seconds.
   With `--host`, if the mixer does not tell where its control port is, the
   page says "Searching the ports of" its address, with a percentage; that
   can take a few minutes, and it is fine to wait.
5. Once it has found the mixer it shows the mixer's channels, with an orange
   bar saying **View only**. That is expected: the mixer does not let a new
   device change anything until it is allowed.

   ![View only](screenshots/view-only.png)

   On the mixer's own screen press **Menu**, then **Remote Control**, then
   **Devices**. Find the name the orange bar mentions (it starts with
   `WebRemote`), select it and switch on its access. Then tap **Check again**
   on the iPad. The orange bar goes away.

   **The name.** Since version 0.1.11 each iPad has a name of its own on
   the mixer, `WebRemoteiPad` and four letters or digits, such as
   `WebRemoteiPadC7AM`. a-Shell prints it at the start. It stays the same
   from then on (it is kept in the file `tmremote-name.txt` next to
   `tmremote.pyz`), so the mixer can give each iPad its own rights. Before
   0.1.11 every iPad was called `WebRemoteLocalhost`. **If you used an
   older version:** the new name is new to the mixer, so you get View only
   once more and allow the new name as above. Or keep the old name and its
   rights by starting once with a name of your choosing:

   ```sh
   python3 tmremote.pyz --ipad --name WebRemoteLocalhost
   ```

   A name given this way is remembered; it is not needed again. Letters and
   digits only. Any name you will know again in the mixer's list of devices
   can be given like this, `--name StageiPad` for example; being new to the
   mixer, it has to be allowed there once.
6. Now compare with the mixer's screen before trusting it:
   * move a fader on the iPad and watch it move on the mixer;
   * move one on the mixer and watch the iPad;
   * a mute, an aux send, one EQ band.
7. **Phantom power (48 V), the first time.** New in version 0.1.6; it
   works on the one real mixer it has been tried on. Pick a
   channel with nothing plugged in, tap its name, and under "Microphone" tap
   the switch, then tap it again when it says "Tap again: 48 V on". The 48
   light on the mixer's own screen should come on. Switch it off the same
   way. As on the mixer itself: mute the channel before switching phantom
   power, and do not switch it on for a ribbon microphone or for anything
   that is not meant to get 48 V.
8. **Look at the meters.** Each of inputs 1 to 16 has a thin bar beside
   its fader. It shows the signal coming into that input, whatever its
   fader and mute are doing. Main has two, left and right. A bar is made
   like the mixer's own meter: green up to the white line, which is the
   meter's 0 mark, yellow above it, and red all the way while the channel
   clips. The small lines beside a bar are 10 dB apart. Tap a channel's
   name and the level is there as a number above the fader, in decibels
   from the 0 mark. If the meters cause any trouble, add `--no-meters` to
   the command and the remote behaves as it did before they came.
9. **Make a channel clip** (version 0.1.10 or newer, amplifiers off). The
   small light above its meter turns red and stays red after the signal
   is gone, and the button for that group of channels at the bottom turns
   red too. Tap the light to put it out, or **Clear clip** at the right
   for all of them. This clears the lights on this page only: the clip
   indicators on the mixer and in QSC's app are cleared there, as before.
   That is how the mixer works: it tells nobody when Clear Clip is pressed,
   so every device clears its own. On a real mixer the lights came on with
   the mixer's own, and a light that was cleared stayed out.
10. **Try the panel at the right of the Main fader** (amplifiers off).
    Touch a fader: it turns white, its strip gets a white edge and its
    name appears at the top of the panel. **▲** and **▼** now move that
    fader by 1 dB a tap, or by 0.1 dB with **Fine** on. Touch a pan slider
    instead and the arrows turn to **▶** and **◀**: they move the pan by 5
    a tap, or by 1 with **Fine** (since version 0.1.11). **FX Mute** mutes
    the effects, like the FX mute on the mixer. **Clear cue** switches off
    every cue that is on. All of these work on a real mixer.
11. **Meters for the other channels, as a trial** (version 0.1.11,
    amplifiers off). Stop the remote (`q` and Return at the command line)
    and start it with one more word:

    ```sh
    python3 tmremote.pyz --ipad --more-meters
    ```

    The stereo inputs, 2-track playback and record, the FX returns and the
    aux outputs now get a meter and a clip light as well, with two bars
    where the channel is stereo. This asks the mixer for levels in a way
    that follows from how it numbers its channels. A first trial on a real
    mixer went well, but it is not finished and no log of it has been read,
    which is why it is not on by itself yet. It changes no
    setting on the mixer. If the mixer does not answer for some channels,
    those simply get no meter and the rest carries on. What helps: put a
    signal through a stereo input, an FX return and an aux output, compare
    the bars with QSC's app (do they move alike, are left and right the
    right way round), then stop the remote and send `tmremote.log`.
    Without `--more-meters` the remote asks the mixer nothing new.

## While mixing

* **Keep a-Shell on screen.** When the iPad locks or another app comes to
  the front, iOS freezes a-Shell and the remote stops until you come back.
  It then reconnects and catches up with the mixer by itself (seen on a real
  iPad: within three seconds, after two minutes away). If it stays stuck,
  close a-Shell and start it again.
* Set **Auto-Lock to Never** for the gig: Settings → Display & Brightness →
  Auto-Lock.
* The mixer's own screen keeps working throughout, whatever the iPad does.

## Starting it with one tap

Typing the command each time gets old. The Shortcuts app can do it. These
steps follow a-Shell's documentation and are untried:

1. Open **Shortcuts**, tap **+** for a new shortcut.
2. Add the action **Execute Command** (search for "a-Shell").
3. As the command, enter `python3 ~/Documents/tmremote.pyz --ipad`. The
   `~/Documents/` part is needed here: shortcuts start in a different folder
   from the one a-Shell opens in.
4. Tap the small arrow on the action and set it to run **In App**.
5. Name it, then use Share → **Add to Home Screen**.

In a-Shell itself, the up-arrow key also brings back the last command.

## When it does not work

First close a-Shell completely (swipe it away), open it again and run the
command once more. If it still does not work, these help whoever is looking
into it:

1. **The log.** Every run with `--ipad` writes `tmremote.log` next to
   `tmremote.pyz`, and keeps the run before it as `tmremote.log.1`. In the
   Files app they are under On My iPad → a-Shell. The log names the mixer and
   the network addresses involved, and says which controls were changed, by
   their numbers in the mixer's settings. It also notes what the mixer
   reports about settings the page has no control for, by the names the
   mixer gives them (such as `In 1 > Comp > Mode`), which is how missing
   controls get added: use the control on the mixer, then send the log. No
   passwords, and no channel names.
2. **A screenshot of a-Shell** showing what it printed.
3. **A screenshot of the Connection panel:** tap the mixer name (or the
   coloured dot) at the top left of the mixer page.
4. **What this prints** (it only looks, it changes nothing on the mixer;
   add `--host` and the address if you use one):

   ```sh
   python3 tmremote.pyz --ipad --discover
   ```

Common cases:

| What you see | What it means |
|--------------|---------------|
| `python3: can't open file` | The download in step 2 did not happen in this folder. Run step 2 again, then the command. |
| `Fatal Python error` … `failed to read thread state` | An earlier run is still half-alive inside a-Shell, for example after Ctrl-C. Close a-Shell completely (swipe it away), open it again and run the command once. |
| The mixer page is gone and a-Shell shows its command line, without a `$` at the end | The remote is still running. Press Return and the page comes back. This needs version 0.1.4 or newer; with an older one, close a-Shell, open it again, download again (step 2) and start over. |
| Ctrl-C does nothing | Type `q` and press Return instead (version 0.1.4 or newer), or close a-Shell. |
| Text appears but no mixer page | An old version: 0.1.0 could not open the page. Download again (step 2). If it still happens, a-Shell prints an address after a few seconds: follow what it says there, and send the log. |
| The page opens but never connects, even with `--demo`, and a-Shell keeps printing `mixer link failed` | Versions before 0.1.2 did this on the iPad. Close a-Shell, open it again, download again (step 2) and check that `python3 tmremote.pyz --version` prints 0.1.2 or newer. |
| "nothing answers at …" although the mixer is on and at that address | Versions before 0.1.3 said this about a real mixer. Close a-Shell, open it again, download again (step 2) and check that `python3 tmremote.pyz --version` prints 0.1.3 or newer. |
| "no mixer answered on this network" | The remote asked every address of the iPad's network and none was a mixer. Is the mixer on, and on the same Wi-Fi as the iPad? It asks again by itself after a while; **Check again** on the page asks at once. If the mixer is there and still not found, use `--host` (step 4.2) and send the log. |
| "nothing answers at 192.168.1.1" | The iPad is not on the mixer's Wi-Fi. If the mixer has joined another network, use `--host` (step 4.2). |
| "this device cannot connect to … at all" | Wi-Fi is off, or a-Shell was not allowed onto the local network (step 4.3). |
| "Searching the ports of …" with a percentage | The mixer did not say where its control port is, so every port is tried. Let it run; it can take a few minutes. |
| No meter bars on inputs 9 to 16, but on 1 to 8 | The mixer did not answer when asked for those levels, so the remote stopped asking until it is started again. Tap the mixer name: the Connection panel says so under `meters`. Send a screenshot of that, or the log. |
| No meter bars at all | Older than 0.1.8 (download again, step 2), or started with `--no-meters`. |
| "no TouchMix found at 192.168.1.1" | Something is at that address, but not the mixer: typically a home router. The mixer has joined that network and has another address; use `--host` as above. |
| It keeps saying "Looking for the mixer" and "no TouchMix found" | The search went through every port without finding the mixer. Tap the mixer name, then **Reload from mixer** to search again, and send the log. |
| The **FX**, **Aux** or **DCA** button at the bottom is dimmed, or (before version 0.1.12) gone, and those strips with it | An aux or FX mix is chosen at the top, and those strips are not part of such a mix. Tap **Main** at the top: they are all there. |
| "View only" does not go away | The name has to be allowed on the mixer itself (step 4.5), then **Check again**. |
| "View only" after updating to 0.1.11, where it worked before | The iPad now has a name of its own, which the mixer has not seen. Allow the new name on the mixer, or go back to the old one with `--name WebRemoteLocalhost` (step 4.5). |
| With `--more-meters`: no bars on some of the other channels | The mixer did not answer for them, or answered with something that is no level, so the remote left them out. Tap the mixer name: the Connection panel says which under `meters`. Send a screenshot of that, or the log. |
| The page is blank after coming back to a-Shell | Close a-Shell and start again. |
| The faders move here but not on the mixer, or the wrong thing moves | Stop and report it. That is exactly what the first test is for. |

Please open an issue on
[GitHub](https://github.com/ericsukalac/touchmix-web-remote/issues) with what
you found, whether it worked or not.
