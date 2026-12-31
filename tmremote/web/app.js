/* Touch UI for the TouchMix web remote.
 *
 * The bridge sends a layout (channels, mixes, controls) and every control's
 * value as a number from 0 to 1, the same scale the mixer uses on the wire.
 * This page shows those values in real units and sends changes back.
 * Plain JavaScript on purpose: no build step, and it has to run on old iPads.
 */
(function () {
  'use strict';

  var CID = Math.random().toString(36).slice(2, 10);   // tells our own changes from other people's
  var S = {
    layout: null,       // from the bridge
    values: {},         // param id -> 0..1
    metered: {},        // channel key -> number of meter bars, for the channels that have a meter
    meters: {},         // channel key -> level, 0 to 1 on the mixer's meter (Main: [left, right]); not there: none
    meter: { segments: 48, zero: 37, db: 50 },   // the mixer's meter: its segments, how many end at its 0 mark, the dB it spans
    clips: {},          // channel key -> true while its clip light is on
    view: false,        // the bridge wants to know which strips are on the screen (--more-meters)
    sel: null,          // the fader or pan slider the arrows of the side panel move: {id, label}
    fine: false,        // those arrows move a fader by 0.1 dB instead of 1 dB, a pan slider by 1 instead of 5
    status: null,       // mixer link state, from the bridge
    bridge: false,      // is the event stream to the bridge up
    mix: 'main',
    detail: null,       // key of the channel open in the detail panel
    detailTab: 0
  };
  var held = {};        // param id -> number of fingers on it
  var binds = {};       // param id -> [{g: group, fn: update}]
  var meterBinds = {};  // channel key -> [{g: group, fn: update}]
  var clipBinds = {};   // channel key -> [{g: group, fn: update}]
  var faderNodes = [];  // every fader and pan slider on the page: {g: group, id: param id, node: element}
  var bankKeys = [];    // every button of the bottom bar: {b: button, keys: the channels it leads to}

  function $(id) { return document.getElementById(id); }

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }

  function clamp(x) { return x < 0 ? 0 : x > 1 ? 1 : x; }

  // ------------------------------------------------------------ scaling

  function curveOf(id) { return S.layout.curves[S.layout.ctl[id]]; }

  function fromNorm(c, x) {
    switch (c.k) {
      case 'fader': return c.lo + (c.hi - c.lo) * Math.pow(x, 0.69);
      case 'switch': return x >= 0.5 ? 1 : 0;
      case 'exp': return c.lo * Math.pow(c.hi / c.lo, x);
      case 'expoff': return c.lo + (c.hi - c.lo) * (Math.pow(c.r, x) - 1) / (c.r - 1);
      default: return c.lo + (c.hi - c.lo) * x;
    }
  }

  function faderNorm(db) { return Math.pow((db + 55) / 67, 1 / 0.69); }

  function signed(v, digits) {
    var s = v.toFixed(digits);
    if (parseFloat(s) === 0) return (0).toFixed(digits);
    return v > 0 ? '+' + s : s;
  }

  function fmt(c, x, short) {
    var v = fromNorm(c, x);
    if (c.k === 'fader') return x <= 0 ? '-\u221e' : signed(v, 1);
    if (c.k === 'switch') return v ? 'On' : 'Off';
    switch (c.u) {
      case 'dB': return signed(v, 1) + (short ? '' : ' dB');
      case 'Hz':
        if (v >= 1000) return (v / 1000).toFixed(v >= 10000 ? 1 : 2) + ' kHz';
        return (v < 100 ? v.toFixed(1) : Math.round(v)) + ' Hz';
      case 'ms': return (v < 10 ? v.toFixed(2) : v < 100 ? v.toFixed(1) : Math.round(v)) + ' ms';
      case ':1': return v.toFixed(v < 10 ? 1 : 0) + ':1';
      case 'pan':
        var p = Math.round(v);
        return p === 0 ? 'C' : p < 0 ? 'L' + (-p) : 'R' + p;
      default: return Math.abs(v) >= 100 ? String(Math.round(v)) : v.toFixed(Math.abs(v) < 10 ? 2 : 1);
    }
  }

  // ------------------------------------------------------------ state

  function val(id) { var v = S.values[id]; return v == null ? 0 : v; }

  function bind(group, id, fn) {
    if (id == null) return;
    (binds[id] = binds[id] || []).push({ g: group, fn: fn });
    fn(val(id));
  }

  function unbind(group) {
    [binds, meterBinds, clipBinds].forEach(function (all) {
      Object.keys(all).forEach(function (id) {
        all[id] = all[id].filter(function (b) { return b.g !== group; });
        if (!all[id].length) delete all[id];
      });
    });
    faderNodes = faderNodes.filter(function (f) { return f.g !== group; });
  }

  // ------------------------------------------------------------ meters

  /* A level is where that signal stands on the mixer's own meter: 0 with
   * nothing lit, 1 with all of it. QSC's meter is made of segments and lights
   * the nearest whole number of them: green ones up to its 0 mark, yellow ones
   * above, and a last one that means clipping and turns the whole meter red.
   * The bars here do the same, so that a bar and the mixer's meter agree: a
   * bar is red for as long as the signal clips and no longer. What stays on
   * after a clip is the clip light above the bar. */
  var MARKS = [10, -10, -20, -30];    // dB from the meter's 0 mark that get a small line beside the bar

  function levelsOf(key) {
    var v = S.meters[key];
    return v == null ? [] : v instanceof Array ? v : [v];
  }

  function bindMeter(group, key, fn) {
    (meterBinds[key] = meterBinds[key] || []).push({ g: group, fn: fn });
    fn(levelsOf(key));
  }

  function setMeters(levels) {
    S.meters = levels || {};
    Object.keys(meterBinds).forEach(function (key) {
      var now = levelsOf(key);
      meterBinds[key].forEach(function (b) { b.fn(now); });
    });
  }

  /* How many segments the mixer's meter lights at this level. */
  function segmentsLit(level) {
    var n = S.meter.segments;
    return level > 0 ? Math.max(0, Math.min(n, Math.round(level * n))) : 0;
  }

  function showBar(bar, level) {
    var n = S.meter.segments, lit = segmentsLit(level);
    bar.style.setProperty('--m', (lit / n).toFixed(4));
    bar.classList.toggle('clip', lit >= n);
  }

  /* The meter spans S.meter.db decibels, so much to a decibel everywhere;
   * its 0 mark is where the green segments end. */
  function meterZero() { return S.meter.zero / S.meter.segments; }
  function meterSpan() { return S.meter.db > 0 ? S.meter.db : 50; }

  /* The bars beside a fader: one, or two for left and right. */
  function buildMeter(group, key) {
    var meter = el('div', 'meter' + (S.metered[key] > 1 ? ' two' : ''));
    meter.style.setProperty('--n', S.meter.segments);
    meter.style.setProperty('--z', (100 * S.meter.zero / S.meter.segments).toFixed(3) + '%');
    var bars = [];
    for (var i = 0; i < (S.metered[key] || 1); i++) {
      var bar = el('div', 'bar');
      bar.appendChild(el('div', 'dark'));
      meter.appendChild(bar);
      bars.push(bar);
    }
    meter.appendChild(el('div', 'zero'));
    MARKS.forEach(function (db) {
      var place = meterZero() + db / meterSpan();
      if (place <= 0 || place >= 1) return;
      var mark = el('div', 'mark');
      mark.style.bottom = (100 * place).toFixed(3) + '%';
      meter.appendChild(mark);
    });
    bindMeter(group, key, function (levels) {
      bars.forEach(function (bar, n) {
        showBar(bar, levels.length ? levels[Math.min(n, levels.length - 1)] : 0);
      });
    });
    return meter;
  }

  /* The same levels as numbers, for the strip of the channel that is open:
   * decibels from the meter's 0 mark. Below the meter's first segment there
   * is nothing to tell, and at its last one only that it clips. */
  function levelText(v) {
    if (!(v > 0)) return '-\u221e';
    if (segmentsLit(v) >= S.meter.segments) return 'clip';
    return signed((v - meterZero()) * meterSpan(), 1);
  }

  function buildLevelText(group, key) {
    var out = el('div', 'level');
    bindMeter(group, key, function (levels) {
      var parts = (levels.length ? levels : [0]).map(levelText);
      var clipOnly = parts.every(function (t) { return t === 'clip'; });
      out.textContent = parts.join(' / ') + (clipOnly ? '' : ' dB');
    });
    return out;
  }

  // ------------------------------------------------------------ clip lights

  /* A clip light goes on when its channel clips and stays on until it is
   * cleared: tap it, or tap Clear clip for all of them. The bridge keeps them,
   * so every page shows the same ones. They are the page's own: the mixer's
   * clip lights are cleared on the mixer. */
  function bindClip(group, key, fn) {
    (clipBinds[key] = clipBinds[key] || []).push({ g: group, fn: fn });
    fn(!!S.clips[key]);
  }

  function setClips(keys) {
    var on = {};
    (keys || []).forEach(function (key) { on[key] = true; });
    S.clips = on;
    Object.keys(clipBinds).forEach(function (key) {
      clipBinds[key].forEach(function (b) { b.fn(!!on[key]); });
    });
    showBankClips();
  }

  function anyClip() { return Object.keys(S.clips).length > 0; }

  /* keys: the channels to clear, or nothing for all of them. */
  function clearClips(keys) {
    setClips(Object.keys(S.clips).filter(function (key) { return keys && keys.indexOf(key) < 0; }));
    fetch('api/clips', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ clear: keys || 'all' })
    }).then(function (r) { if (!r.ok) resync(); }, resync);     // not cleared after all: show what is the case
  }

  function buildClipLamp(group, key) {
    var lamp = el('button', 'cliplamp');
    lamp.type = 'button';
    lamp.setAttribute('aria-label', 'Clip light');
    lamp.appendChild(el('span'));
    bindClip(group, key, function (on) { lamp.classList.toggle('on', on); });
    lamp.addEventListener('pointerdown', function (e) { e.stopPropagation(); });   // not the start of a fader move
    lamp.addEventListener('click', function () { if (S.clips[key]) clearClips([key]); });
    return lamp;
  }

  /* A button of the bottom bar turns red while a channel it leads to has
   * its clip light on, as the small faders at the top of QSC's app do. */
  function showBankClips() {
    bankKeys.forEach(function (bank) {
      bank.b.classList.toggle('clip', bank.keys.some(function (key) { return S.clips[key]; }));
    });
  }

  function apply(id, v) {
    S.values[id] = v;
    var list = binds[id];
    if (list) for (var i = 0; i < list.length; i++) list[i].fn(v);
  }

  function locked() { return document.body.classList.contains('locked'); }

  // ------------------------------------------------------------ sending

  var pending = {};
  var inflight = false;
  var failures = 0;
  var once = {};          // controls whose changes are sent once and never tried again (guardedButton)

  function send(id, v) {
    if (locked()) return;
    apply(id, v);
    pending[id] = v;
    pump();
  }

  function pump() {
    if (inflight) return;
    var ids = Object.keys(pending);
    if (!ids.length) return;
    var batch = pending;
    pending = {};
    inflight = true;
    var changes = ids.map(function (id) { return [Number(id), batch[id]]; });

    fetch('api/set', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cid: CID, changes: changes })
    }).then(function (r) {
      failures = 0;
      if (!r.ok) resync();              // the bridge refused (mixer offline or no access): show the truth
    }, function () {
      // the request never arrived: try again, unless a newer value is already waiting.
      // Not for a switch that asked twice: that one must not happen later, on its own.
      if (++failures <= 3) {
        var dropped = false;
        ids.forEach(function (id) {
          if (once[id]) dropped = true;
          else if (!(id in pending)) pending[id] = batch[id];
        });
        if (dropped) resync();          // show what the mixer has instead
      } else {
        failures = 0;
        resync();
      }
    }).then(function () {
      inflight = false;
      if (Object.keys(pending).length) setTimeout(pump, failures ? 400 : 25);
    });
  }

  // ------------------------------------------------------------ controls

  function hold(id) { held[id] = (held[id] || 0) + 1; }
  function release(id) {
    // keep ignoring the mixer's echo of our own moves for a moment after letting go
    setTimeout(function () { if (held[id]) held[id]--; }, 300);
  }

  /* Dragging moves a control relative to where it was: touching a fader
   * never makes it jump. A few pixels of movement are needed before it
   * engages, which also lets a sideways swipe scroll the strips instead. */
  function attachDrag(node, id, vertical, travel, shape) {
    var drag = null;

    node.addEventListener('pointerdown', function (e) {
      if (locked() || drag || (e.pointerType === 'mouse' && e.button !== 0)) return;
      drag = { pointer: e.pointerId, pos: vertical ? e.clientY : e.clientX, v: val(id), active: false };
      try { node.setPointerCapture(e.pointerId); } catch (err) { /* older browsers */ }
    });

    node.addEventListener('pointermove', function (e) {
      if (!drag || e.pointerId !== drag.pointer) return;
      var pos = vertical ? e.clientY : e.clientX;
      var d = vertical ? drag.pos - pos : pos - drag.pos;
      if (!drag.active) {
        if (Math.abs(d) < 5) return;
        drag.active = true;
        drag.pos = pos;               // start from here, so engaging does not nudge the value
        drag.v = val(id);
        d = 0;
        hold(id);
        node.classList.add('drag');
      }
      var range = travel();
      if (range > 0) {
        var v = clamp(drag.v + d / range);
        send(id, shape ? shape(v) : v);
      }
      e.preventDefault();
    });

    function end(e) {
      if (!drag || e.pointerId !== drag.pointer) return;
      if (drag.active) {
        release(id);
        node.classList.remove('drag');
      }
      drag = null;
    }
    node.addEventListener('pointerup', end);
    node.addEventListener('pointercancel', end);
    node.addEventListener('lostpointercapture', end);
  }

  function toggleButton(group, id, cls, label) {
    var b = el('button', cls, label);
    b.type = 'button';
    bind(group, id, function (v) { b.classList.toggle('on', v >= 0.5); });
    b.addEventListener('click', function () { send(id, val(id) >= 0.5 ? 0 : 1); });
    return b;
  }

  var TICKS = [10, 5, 0, -5, -10, -20, -30, -40];

  function buildFader(group, id, onValue, meterKey, label) {
    var f = el('div', 'fader');
    TICKS.forEach(function (db) {
      var t = el('div', 'tick' + (db === 0 ? ' zero' : '') + (db === 5 || db === -5 || db === -30 ? ' minor' : ''));
      t.style.setProperty('--p', faderNorm(db).toFixed(4));
      t.appendChild(el('span', null, db === 0 ? '0' : String(Math.abs(db))));
      f.appendChild(t);
    });
    f.appendChild(el('div', 'rail'));
    if (meterKey && S.metered[meterKey]) {
      f.appendChild(buildMeter(group, meterKey));
      f.appendChild(buildClipLamp(group, meterKey));
    }
    var cap = el('div', 'cap');
    f.appendChild(cap);
    bind(group, id, function (v) {
      f.style.setProperty('--v', v);
      if (onValue) onValue(v);
    });
    attachDrag(f, id, true, function () { return f.clientHeight - cap.offsetHeight; });
    selectable(group, id, f, label || '');
    return f;
  }

  /* Touching a fader or a pan slider selects it for the arrows of the side panel. */
  function selectable(group, id, node, label) {
    faderNodes.push({ g: group, id: id, node: node });
    node.addEventListener('pointerdown', function () { selectControl(id, label); });
    if (S.sel && S.sel.id === id) node.classList.add('sel');
  }

  // ------------------------------------------------------------ side panel

  /* The fader or pan slider that was touched last is the selected one, and
   * is marked as such. The arrows of the side panel move it: a fader by 1 dB
   * a tap, or by 0.1 dB with Fine on; a pan slider by 5, or by 1 with Fine. */
  function selectControl(id, label) {
    if (S.sel && S.sel.id === id) return;
    S.sel = { id: id, label: label };
    showSelected();
  }

  function isPan(id) { var c = curveOf(id); return !!c && c.u === 'pan'; }

  function showSelected() {
    if (S.sel && !faderNodes.some(function (f) { return f.id === S.sel.id; })) S.sel = null;   // gone from the page
    faderNodes.forEach(function (f) {
      var on = !!S.sel && f.id === S.sel.id;
      f.node.classList.toggle('sel', on);
    });
    var strips = document.querySelectorAll('.strip');
    for (var i = 0; i < strips.length; i++) {
      strips[i].classList.toggle('hassel', !!strips[i].querySelector('.sel'));
    }
    unbind('sel');
    var name = $('sideName'), value = $('sideValue');
    if (!name) return;
    name.textContent = S.sel ? S.sel.label : 'Touch a';
    value.textContent = S.sel ? '' : 'fader/pan';
    $('side').classList.toggle('nosel', !S.sel);
    var pan = !!S.sel && isPan(S.sel.id);
    var up = $('sideUp'), down = $('sideDown');
    if (up && down) {
      // a pan slider goes sideways, and so do its arrows: the upper one to the right
      up.textContent = pan ? '\u25b6' : '\u25b2';
      down.textContent = pan ? '\u25c0' : '\u25bc';
      up.setAttribute('aria-label', pan ? 'Selected pan to the right' : 'Selected fader up');
      down.setAttribute('aria-label', pan ? 'Selected pan to the left' : 'Selected fader down');
    }
    if (S.sel) {
      var curve = curveOf(S.sel.id);
      bind('sel', S.sel.id, function (v) { value.textContent = fmt(curve, v); });
    }
  }

  function nudgeSelected(sign) {
    if (!S.sel || locked()) return;
    var id = S.sel.id, c = curveOf(id);
    if (!c) return;
    if (c.k === 'fader') {
      var db = fromNorm(c, val(id)) + sign * (S.fine ? 0.1 : 1);
      db = Math.round(10 * Math.min(c.hi, Math.max(c.lo, db))) / 10;     // on tenths, as the strips show it
      send(id, clamp(Math.pow((db - c.lo) / (c.hi - c.lo), 1 / 0.69)));
    } else if (c.u === 'pan' && c.hi > c.lo) {
      var p = Math.round(fromNorm(c, val(id))) + sign * (S.fine ? 1 : 5);    // on whole numbers, as shown
      p = Math.min(c.hi, Math.max(c.lo, p));
      send(id, clamp((p - c.lo) / (c.hi - c.lo)));
    }
  }

  function cueIds() {
    var ids = [];
    S.layout.channels.forEach(function (ch) { if (ch.strip && ch.strip.s != null) ids.push(ch.strip.s); });
    return ids;
  }

  function sideButton(cls, label, onClick) {
    var b = el('button', cls, label);
    b.type = 'button';
    b.addEventListener('click', onClick);
    return b;
  }

  function renderSide() {
    var box = $('side');
    unbind('side');
    box.textContent = '';

    var sel = el('div', 'selname');
    var name = el('span', 'nm'), value = el('span', 'val');
    name.id = 'sideName';
    value.id = 'sideValue';
    sel.appendChild(name);
    sel.appendChild(value);
    box.appendChild(sel);
    var up = sideButton('arrow', '\u25b2', function () { nudgeSelected(1); });
    var down = sideButton('arrow', '\u25bc', function () { nudgeSelected(-1); });
    up.id = 'sideUp';
    down.id = 'sideDown';
    box.appendChild(up);
    box.appendChild(down);
    var fine = sideButton('fine' + (S.fine ? ' on' : ''), 'FINE', function () {
      S.fine = !S.fine;
      fine.classList.toggle('on', S.fine);
    });
    box.appendChild(fine);

    box.appendChild(el('div', 'space'));

    var fx = chan('mgfx');
    if (fx && fx.strip.m != null) box.appendChild(toggleButton('side', fx.strip.m, 'fx', 'FX MUTE'));

    var cues = cueIds();
    if (cues.length) {
      var cue = sideButton('cue', 'CLEAR CUE', function () {
        cues.forEach(function (id) { if (val(id) >= 0.5) send(id, 0); });
      });
      cues.forEach(function (id) {
        bind('side', id, function () {
          cue.classList.toggle('on', cues.some(function (other) { return val(other) >= 0.5; }));
        });
      });
      box.appendChild(cue);
    }

    if (Object.keys(S.metered).length) {
      var clip = sideButton('clip', 'CLEAR CLIP', function () { if (anyClip()) clearClips(); });
      Object.keys(S.metered).forEach(function (key) {
        bindClip('side', key, function () { clip.classList.toggle('on', anyClip()); });
      });
      box.appendChild(clip);
    }
    showSelected();
  }

  // ------------------------------------------------------------ strips

  function chan(key) {
    var list = S.layout.channels;
    for (var i = 0; i < list.length; i++) if (list[i].key === key) return list[i];
    return null;
  }

  function currentMix() {
    var list = S.layout.mixes;
    for (var i = 0; i < list.length; i++) if (list[i].key === S.mix) return list[i];
    S.mix = list.length ? list[0].key : 'main';
    return list[0] || { key: 'main', kind: 'main', label: 'Main' };
  }

  /* The pan slider of a strip. It is small, so a finger has to travel twice
   * its width for the whole range, and it catches at the centre. */
  function buildPan(group, id, label) {
    var pan = el('div', 'pan has');
    var out = el('span', 'pv');
    var track = el('div', 'track');
    track.appendChild(el('div', 'mid'));
    var dot = el('div', 'dot');
    track.appendChild(dot);
    pan.appendChild(out);
    pan.appendChild(track);
    var curve = curveOf(id);
    bind(group, id, function (v) {
      pan.style.setProperty('--v', v);
      out.textContent = fmt(curve, v);
    });
    attachDrag(pan, id, false, function () { return 2 * (track.clientWidth - dot.offsetWidth); },
               function (v) { return Math.abs(v - 0.5) < 0.02 ? 0.5 : v; });
    selectable(group, id, pan, label);
    return pan;
  }

  /* ids: {f: fader, m: mute, s: cue, p: pan}; any may be missing. */
  function buildStrip(group, ch, ids, opts) {
    opts = opts || {};
    var strip = el('div', 'strip' + (ids.f == null ? ' nofader' : ''));
    strip.dataset.key = ch.key;
    strip.dataset.group = ch.group;

    var canOpen = ch.sections && ch.sections.length && !opts.noOpen;
    var name = el(canOpen ? 'button' : 'div', 'name' + (canOpen ? '' : ' plain') + (ch.name ? '' : ' only'));
    name.appendChild(el('span', 'num', ch.label));
    if (ch.name) name.appendChild(el('span', 'nm', ch.name));
    if (canOpen) {
      name.type = 'button';
      name.addEventListener('click', function () { openDetail(ch.key); });
    }
    strip.appendChild(name);

    var called = (ch.group === 'in' ? 'In ' : '') + ch.label;
    if (ids.p != null) {
      strip.appendChild(buildPan(group, ids.p, called + ' pan'));
    } else if (!opts.compact) {
      strip.appendChild(el('div', 'pan'));
    }

    // The mixer's own strip lights: phantom power, gate, compressor, playback.
    var lights = el('div', 'lights');
    (ch.lights || []).forEach(function (light) {
      var lamp = el('span', 'lamp ' + light.c, light.l);
      bind(group, light.i, function (v) { lamp.classList.toggle('on', v >= 0.5); });
      lights.appendChild(lamp);
    });
    strip.appendChild(lights);

    strip.appendChild(ids.s != null ? toggleButton(group, ids.s, 'btn cue', 'CUE') : el('div', 'btn none'));
    if (ids.m != null) {
      var mute = toggleButton(group, ids.m, 'btn mute', 'MUTE');
      bind(group, ids.m, function (v) { strip.classList.toggle('muted', v >= 0.5); });
      strip.appendChild(mute);
    } else {
      strip.appendChild(el('div', 'btn none'));
    }

    if (ids.f != null) {
      var db = el('div', 'db');
      var fc = curveOf(ids.f);
      if (opts.level && S.metered[ch.key]) strip.appendChild(buildLevelText(group, ch.key));
      strip.appendChild(buildFader(group, ids.f, function (v) { db.textContent = fmt(fc, v); }, ch.key, called));
      strip.appendChild(db);
    }
    return strip;
  }

  function stripIds(ch, mix) {
    if (mix.kind === 'main') return ch.strip;
    var send = ch.sends && ch.sends[mix.key];
    if (!send) return null;
    return { f: send.l, m: send.m, s: ch.strip.s };      // no pan: a send has none
  }

  function renderStrips() {
    var box = $('strips');
    var scroll = box.scrollLeft;
    unbind('strips');
    box.textContent = '';
    var mix = currentMix();
    var lastGroup = null, count = 0;
    S.layout.channels.forEach(function (ch) {
      if (ch.group === 'main') return;
      var ids = stripIds(ch, mix);
      if (!ids) return;
      if (lastGroup !== null && ch.group !== lastGroup) box.appendChild(el('div', 'gap'));
      if (ch.group === 'in' && lastGroup === 'in' && count % 8 === 0) box.appendChild(el('div', 'gap'));
      count = ch.group === lastGroup ? count + 1 : 1;
      lastGroup = ch.group;
      box.appendChild(buildStrip('strips', ch, ids));
    });
    box.scrollLeft = scroll;
    renderBanks();
  }

  function renderMaster() {
    var box = $('master');
    unbind('master');
    box.textContent = '';
    var mix = currentMix();
    var ch = chan(mix.key);
    if (!ch) return;
    box.appendChild(buildStrip('master', ch, ch.strip));
  }

  function renderMixes() {
    var nav = $('mixes');
    nav.textContent = '';
    var current = currentMix();
    S.layout.mixes.forEach(function (mix) {
      var b = el('button', mix.key === current.key ? 'sel' : null, mix.label);
      b.type = 'button';
      var ch = chan(mix.key);
      if (ch && ch.name && mix.kind !== 'main') b.appendChild(el('small', null, ch.name));
      b.addEventListener('click', function () { selectMix(mix.key); });
      nav.appendChild(b);
    });
    document.body.classList.remove('mix-main', 'mix-aux', 'mix-fx');
    document.body.classList.add('mix-' + current.kind);
  }

  function selectMix(key) {
    if (S.mix === key) return;
    S.mix = key;
    renderMixes();
    renderStrips();
    renderMaster();
    showSelected();
    viewChanged();
    var sel = $('mixes').querySelector('.sel');
    if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  function renderBanks() {
    var bar = $('banks');
    bar.textContent = '';
    bankKeys = [];
    var strips = $('strips').querySelectorAll('.strip');
    var titles = {};
    S.layout.groups.forEach(function (g) { titles[g.key] = g.title; });
    var seen = {}, first = {};
    for (var i = 0; i < strips.length; i++) {
      var s = strips[i], g = s.dataset.group;
      seen[g] = (seen[g] || 0) + 1;
      var label = null;
      if (g === 'in') {
        if ((seen[g] - 1) % 8 === 0) {
          var n = 0;
          for (var j = i; j < strips.length && strips[j].dataset.group === 'in' && n < 8; j++) n++;
          label = seen[g] + '\u2013' + (seen[g] + n - 1);
        }
      } else if (seen[g] === 1) {
        label = titles[g] || g;
      }
      if (label) {
        var b = bankButton(label, s);
        bar.appendChild(b);
        bankKeys.push({ b: b, keys: [] });
        if (!first[g]) first[g] = b;
      }
      if (bankKeys.length) bankKeys[bankKeys.length - 1].keys.push(s.dataset.key);
    }

    // The groups with no strip in this mix keep their place in the bar.
    var away = {};
    S.layout.channels.forEach(function (ch) {
      if (ch.group !== 'main' && !seen[ch.group]) (away[ch.group] = away[ch.group] || []).push(ch.key);
    });
    var order = S.layout.groups.map(function (g) { return g.key; });
    order.forEach(function (g, at) {
      if (!away[g]) return;
      var next = null;
      for (var k = at + 1; k < order.length && !next; k++) next = first[order[k]] || null;
      var b = awayButton(titles[g] || g);
      bar.insertBefore(b, next);
      bankKeys.push({ b: b, keys: away[g] });
    });
    hideNote();
    showBankClips();
  }

  /* An aux mix is made of sends, and the aux masters and the DCAs have none
   * to it; an FX mix has no FX returns in it either. On the mixer such a
   * bank keeps its place in the navigation strip, without its small faders
   * or greyed out. Here its button stays in the bar, dimmed, and a tap on it
   * says where those strips are: with no button at all they look lost. It
   * still turns red when one of them clips. */
  function awayButton(title) {
    var b = el('button', 'away', title);
    b.type = 'button';
    b.setAttribute('aria-disabled', 'true');
    b.addEventListener('click', function () {
      var main = 'Main';
      S.layout.mixes.forEach(function (mix) { if (mix.kind === 'main') main = mix.label; });
      showNote('The ' + title + ' strips are not part of ' + currentMix().label + '. Tap ' + main +
               ' at the top for them.');
    });
    return b;
  }

  /* A line above the bottom bar that goes away by itself, or at a tap. */
  var noteTimer = null;

  function showNote(text) {
    var note = $('note');
    note.textContent = text;
    note.hidden = false;
    clearTimeout(noteTimer);
    noteTimer = setTimeout(hideNote, 6000);
  }

  function hideNote() {
    clearTimeout(noteTimer);
    $('note').hidden = true;
  }

  function bankButton(label, strip) {
    var b = el('button', null, label);
    b.type = 'button';
    b.addEventListener('click', function () {
      var box = $('strips');
      var left = strip.offsetLeft - box.offsetLeft - 6;
      if (box.scrollTo) box.scrollTo({ left: left, behavior: 'smooth' }); else box.scrollLeft = left;
    });
    return b;
  }

  // ------------------------------------------------------------ what is on the screen

  /* With --more-meters the bridge asks the mixer for the levels of more
   * channels than fit in one request, so it wants to know which strips are
   * on the screen: those it asks for often. The page says so when that
   * changes, and every few seconds, so that the bridge can tell a page that
   * is still open from one that is gone. */
  var viewTimer = null, viewTold = '', viewAt = 0;

  function shownKeys() {
    var keys = [], seen = {};
    function add(key) { if (key && !seen[key]) { seen[key] = true; keys.push(key); } }
    var box = $('strips'), frame = box.getBoundingClientRect();
    var strips = box.querySelectorAll('.strip');
    for (var i = 0; i < strips.length; i++) {
      var r = strips[i].getBoundingClientRect();
      if (r.right > frame.left + 4 && r.left < frame.right - 4) add(strips[i].dataset.key);
    }
    var master = $('master').querySelector('.strip');
    if (master) add(master.dataset.key);
    add(S.detail);
    return keys;
  }

  function tellView(again) {
    if (!S.view || !S.layout || document.hidden) return;
    var keys = shownKeys(), text = keys.join(' ');
    if (!again && text === viewTold) return;
    viewTold = text;
    viewAt = Date.now();
    fetch('api/view', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ cid: CID, keys: keys })
    }).catch(function () { viewTold = ''; });      // the next look tells it again
  }

  function viewChanged() {
    if (!S.view) return;
    if (viewTimer) clearTimeout(viewTimer);
    viewTimer = setTimeout(function () { viewTimer = null; tellView(false); }, 200);
  }

  setInterval(function () { if (Date.now() - viewAt > 9000) tellView(true); }, 3000);

  // ------------------------------------------------------------ detail panel

  function openDetail(key) {
    S.detail = key;
    S.detailTab = 0;
    renderDetail();
    $('detail').hidden = false;
    viewChanged();
  }

  function closeDetail() {
    S.detail = null;
    unbind('detail');
    $('detail').hidden = true;
    showSelected();
    viewChanged();
  }

  function renderDetail() {
    var ch = S.detail && chan(S.detail);
    if (!ch || !ch.sections.length) return closeDetail();
    unbind('detail');
    if (S.detailTab >= ch.sections.length) S.detailTab = 0;
    $('detailTitle').textContent = ch.name ? ch.label + ' \u00b7 ' + ch.name : (ch.group === 'in' ? 'Input ' : '') + ch.label;

    var tabs = $('detailTabs');
    tabs.textContent = '';
    ch.sections.forEach(function (sec, i) {
      var b = el('button', i === S.detailTab ? 'sel' : null, sec.title);
      b.type = 'button';
      b.addEventListener('click', function () { S.detailTab = i; renderDetail(); });
      tabs.appendChild(b);
    });

    var side = $('detailStrip');
    side.textContent = '';
    side.appendChild(buildStrip('detail', ch, ch.strip, { noOpen: true, level: true }));

    var pane = $('detailPane');
    pane.textContent = '';
    pane.scrollTop = 0;
    pane.appendChild(buildSection(ch.sections[S.detailTab]));
    showSelected();
  }

  function sliderRow(c) {
    var curve = curveOf(c.i);
    var row = el('div', 'ctl');
    var head = el('div', 'ctlHead');
    var body = el('div', 'ctlBody');
    head.appendChild(el('span', 'lab', c.l));
    var out = el('span', 'val');
    head.appendChild(out);
    var hs = el('div', 'hs');
    hs.appendChild(el('div', 'rail'));
    hs.appendChild(el('div', 'fill'));
    var knob = el('div', 'knob');
    hs.appendChild(knob);
    bind('detail', c.i, function (v) {
      hs.style.setProperty('--v', v);
      out.textContent = curve.k === 'fader' ? fmt(curve, v) + ' dB' : fmt(curve, v);
    });
    attachDrag(hs, c.i, false, function () { return hs.clientWidth - knob.offsetWidth; });

    function nudge(sign) {
      var b = el('button', 'nudge', sign < 0 ? '\u2212' : '+');
      b.type = 'button';
      b.addEventListener('click', function () { send(c.i, clamp(val(c.i) + sign * 0.005)); });
      return b;
    }
    body.appendChild(nudge(-1));
    body.appendChild(hs);
    body.appendChild(nudge(1));
    if (c.m != null) body.appendChild(toggleButton('detail', c.m, 'toggle mute', 'MUTE'));
    row.appendChild(head);
    row.appendChild(body);
    return row;
  }

  function switchRow(c) {
    var row = el('div', 'row sw');
    row.appendChild(el('span', 'lab', c.l));
    var b = c.ask ? guardedButton('detail', c.i, c.ask) : toggleButton('detail', c.i, 'toggle', '');
    if (!c.ask) bind('detail', c.i, function (v) { b.textContent = v >= 0.5 ? 'On' : 'Off'; });
    row.appendChild(b);
    return row;
  }

  // A switch that takes two taps: the first one only asks ("Tap again: 48 V
  // on"), and the question goes away by itself after a few seconds, or when
  // the switch is changed from somewhere else in the meantime. A second tap
  // right on the heels of the first is one tap that bounced, and is ignored.
  var ASK_FOR = 4000;
  var ASK_MIN = 500;

  function guardedButton(group, id, what) {
    var b = el('button', 'toggle guarded', '');
    b.type = 'button';
    once[id] = true;
    var asking = null;      // the value a second tap would send
    var asked = 0;
    var timer = null;
    function show() {
      var on = val(id) >= 0.5;
      b.classList.toggle('on', on);
      b.classList.toggle('ask', asking !== null);
      b.textContent = asking === null ? (on ? 'On' : 'Off') : 'Tap again: ' + what + (asking ? ' on' : ' off');
    }
    function forget() {
      asking = null;
      if (timer) clearTimeout(timer);
      timer = null;
    }
    bind(group, id, function () { forget(); show(); });
    b.addEventListener('click', function () {
      if (locked()) return;
      if (asking === null) {
        asking = val(id) >= 0.5 ? 0 : 1;
        asked = Date.now();
        timer = setTimeout(function () { forget(); show(); }, ASK_FOR);
        show();
      } else if (Date.now() - asked >= ASK_MIN) {
        var v = asking;
        forget();
        send(id, v);        // shows the new state through the binding
        show();
      }
    });
    return b;
  }

  function buildSection(sec) {
    var root = el('div');

    if (sec.layout === 'toggles') {
      var grid = el('div', 'toggles');
      sec.controls.forEach(function (c) { grid.appendChild(toggleButton('detail', c.i, 'toggle', c.l)); });
      root.appendChild(grid);
      return root;
    }

    if (sec.layout === 'geq') {
      if (sec.enable) {
        var head = el('div', 'card');
        head.appendChild(switchRow(sec.enable));
        root.appendChild(head);
      }
      var geq = el('div', 'geq');
      sec.controls.forEach(function (c) {
        var curve = curveOf(c.i);
        var band = el('div', 'band');
        var out = el('span', 'val');
        var vs = el('div', 'vs');
        vs.appendChild(el('div', 'rail'));
        vs.appendChild(el('div', 'mid'));
        var knob = el('div', 'knob');
        vs.appendChild(knob);
        bind('detail', c.i, function (v) {
          vs.style.setProperty('--v', v);
          out.textContent = fmt(curve, v, true);
        });
        attachDrag(vs, c.i, true, function () { return vs.clientHeight - knob.offsetHeight; });
        band.appendChild(out);
        band.appendChild(vs);
        band.appendChild(el('span', 'lab', c.l));
        geq.appendChild(band);
      });
      root.appendChild(geq);
      return root;
    }

    var cards = el('div', 'cards');
    var card = null, group = null, size = 0;
    sec.controls.forEach(function (c) {
      var g = c.g || '';
      if (card === null || g !== group) {
        card = el('div', 'card');
        if (g) card.appendChild(el('h3', null, g));
        cards.appendChild(card);
        group = g;
        size = 0;
      }
      card.appendChild(curveOf(c.i).k === 'switch' ? switchRow(c) : sliderRow(c));
      if (++size > 6) card.classList.add('wide');     // a long list flows into columns
    });
    root.appendChild(cards);
    return root;
  }

  // ------------------------------------------------------------ status

  function updateStatus() {
    var st = S.status || {};
    var mixer = st.mixer || {};
    var level = 'bad', text = '', cls = 'bad', button = false, lock = true;

    if (!S.bridge) {
      text = 'No contact with the bridge computer. Retrying\u2026';
    } else if (st.state === 'online') {
      if (st.access === 'none') {
        level = 'warn'; cls = '';
        text = 'View only until the mixer allows this controller. On the mixer: Menu \u2192 Remote Control \u2192 ' +
               'Devices, select \u201c' + st.client + '\u201d and switch on all access. Then tap Check again.';
        button = true;
      } else {
        level = 'ok'; lock = false;
        if (st.access === 'partial') {
          cls = 'info';
          text = 'The mixer limits this controller to: ' + (st.accessList || []).join(', ') + '. Other changes are ignored.';
        }
      }
    } else if (st.state === 'syncing' || st.state === 'connecting') {
      level = 'warn'; cls = '';
      text = 'Mixer found. Loading its settings\u2026';
    } else {
      text = 'Looking for the mixer on the network\u2026' + (st.detail ? ' (' + st.detail + ')' : '');
    }

    var body = document.body;
    body.classList.toggle('locked', lock);
    body.classList.toggle('conn-ok', level === 'ok');
    body.classList.toggle('conn-warn', level === 'warn');
    $('mixerName').textContent = mixer.name || 'Mixer';
    var banner = $('banner');
    banner.hidden = !text;
    banner.className = cls;
    $('bannerText').textContent = text;
    $('bannerBtn').hidden = !button;
    if (!$('info').hidden) fillInfo();
  }

  function fillInfo() {
    var st = S.status || {}, mixer = st.mixer || {};
    var rows = [
      ['Bridge', S.bridge ? 'Connected' : 'Not reachable'],
      ['Mixer', st.state === 'online' ? 'Online' : st.state === 'syncing' ? 'Loading' : 'Searching'],
      ['Name', mixer.name || '\u2014'],
      ['Model', mixer.model || '\u2014'],
      ['Firmware', mixer.firmware || '\u2014'],
      ['Mixer address', mixer.ip || '\u2014'],
      ['This controller', st.client || '\u2014'],
      ['Access', st.access === 'all' ? 'Everything' : st.access === 'partial' ? (st.accessList || []).join(', ')
        : st.access === 'none' ? 'None (view only)' : 'Unknown']
    ];
    if (st.detail) rows.push(['Last problem', st.detail]);
    var dl = $('infoList');
    dl.textContent = '';
    rows.forEach(function (r) {
      dl.appendChild(el('dt', null, r[0]));
      dl.appendChild(el('dd', null, r[1]));
    });
  }

  /* What the bridge knows, as text someone can screenshot or copy when asking for help. */
  function loadDetails() {
    var box = $('infoDetails');
    box.textContent = 'Loading\u2026';
    fetch('api/debug').then(function (r) { return r.json(); }).then(function (d) {
      box.textContent = JSON.stringify(d, null, 1);
    }, function () {
      box.textContent = 'The bridge did not answer.';
    });
  }

  function reloadFromMixer() {
    fetch('api/reconnect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' })
      .catch(function () { /* the status banner already says the bridge is unreachable */ });
  }

  // ------------------------------------------------------------ event stream

  var es = null;
  var lastEvent = 0;

  function render() {
    renderMixes();
    renderStrips();
    renderMaster();
    if (S.detail) renderDetail();
    renderSide();
    viewChanged();
  }

  function onInit(d) {
    S.status = d.status;
    S.metered = d.metered || {};
    S.view = !!d.view;
    if (d.meter && d.meter.segments > 0) S.meter = d.meter;
    S.meters = d.meters || {};
    if (d.layout) {
      S.layout = d.layout;
      S.values = d.values || {};
      held = {};
      setClips(d.clips);
      render();
    } else {
      setMeters(S.meters);              // the strips stay as they are, their meters do not
      setClips(d.clips);
    }
    updateStatus();
  }

  function onSet(d) {
    if (!S.layout || d.src === CID) return;
    for (var id in d.v) {
      if (held[id] || id in pending) continue;   // a finger is on it, or a newer local value is on its way
      apply(id, d.v[id]);
    }
  }

  function connect() {
    if (es) es.close();
    es = new EventSource('api/events');
    lastEvent = Date.now();
    function seen() {
      lastEvent = Date.now();
      if (!S.bridge) { S.bridge = true; updateStatus(); }
    }
    es.onopen = seen;
    es.onerror = function () {
      if (S.bridge) { S.bridge = false; updateStatus(); }
      setMeters({});                    // no news of the levels: better none than old ones
    };
    es.addEventListener('init', function (e) { seen(); onInit(JSON.parse(e.data)); });
    es.addEventListener('set', function (e) { seen(); onSet(JSON.parse(e.data)); });
    es.addEventListener('status', function (e) { seen(); S.status = JSON.parse(e.data); updateStatus(); });
    es.addEventListener('meters', function (e) { seen(); setMeters(JSON.parse(e.data)); });
    es.addEventListener('clips', function (e) { seen(); setClips(JSON.parse(e.data)); });
    es.addEventListener('ping', seen);
  }

  function resync() { connect(); }   // a new stream starts with the full current state

  // The stream can die without an error, e.g. while the iPad sleeps.
  setInterval(function () {
    if (!es || es.readyState === 2 || Date.now() - lastEvent > 25000) {
      if (S.bridge) { S.bridge = false; updateStatus(); }
      setMeters({});
      connect();
    }
  }, 4000);
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden && (!es || es.readyState !== 1 || Date.now() - lastEvent > 12000)) connect();
  });

  // ------------------------------------------------------------ wiring

  $('note').addEventListener('click', hideNote);
  $('detailClose').addEventListener('click', closeDetail);
  $('bannerBtn').addEventListener('click', reloadFromMixer);
  $('status').addEventListener('click', function () { fillInfo(); loadDetails(); $('info').hidden = false; });
  $('infoClose').addEventListener('click', function () { $('info').hidden = true; });
  $('infoReload').addEventListener('click', function () { reloadFromMixer(); $('info').hidden = true; });
  $('info').addEventListener('click', function (e) { if (e.target === $('info')) $('info').hidden = true; });
  document.addEventListener('gesturestart', function (e) { e.preventDefault(); });   // no pinch zoom on iOS
  $('strips').addEventListener('scroll', viewChanged);
  window.addEventListener('resize', viewChanged);
  document.addEventListener('visibilitychange', function () { if (!document.hidden) tellView(true); });

  updateStatus();
  connect();
})();
