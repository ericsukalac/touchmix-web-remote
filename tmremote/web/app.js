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
    meter: { segments: 48, zero: 37 },   // the mixer's meter: its segments, and how many end at its 0 mark
    status: null,       // mixer link state, from the bridge
    bridge: false,      // is the event stream to the bridge up
    mix: 'main',
    detail: null,       // key of the channel open in the detail panel
    detailTab: 0
  };
  var held = {};        // param id -> number of fingers on it
  var binds = {};       // param id -> [{g: group, fn: update}]
  var meterBinds = {};  // channel key -> [{g: group, fn: update}]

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
    [binds, meterBinds].forEach(function (all) {
      Object.keys(all).forEach(function (id) {
        all[id] = all[id].filter(function (b) { return b.g !== group; });
        if (!all[id].length) delete all[id];
      });
    });
  }

  // ------------------------------------------------------------ meters

  /* A level is where that signal stands on the mixer's own meter: 0 with
   * nothing lit, 1 with all of it. QSC's meter is made of segments and lights
   * the nearest whole number of them: green ones up to its 0 mark, yellow ones
   * above, and a last one that means clipping and turns the whole meter red.
   * The bars here do the same, so that a bar and the mixer's meter agree. */
  var CLIP_HOLD = 3000;   // ms a bar stays red after clipping; the mixer's stays red until Clear Clip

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
    var n = S.meter.segments, lit = segmentsLit(level), now = Date.now();
    if (lit >= n || bar.lit >= n) bar.clipped = now;      // clipping now, or until now
    bar.lit = lit;
    bar.style.setProperty('--m', (lit / n).toFixed(4));
    var red = bar.clipped != null && now - bar.clipped < CLIP_HOLD;
    bar.classList.toggle('clip', red);
    if (red && !bar.clipTimer) {
      // Looked at again when the hold is over: a level that stays where it is sends no news.
      bar.clipTimer = setTimeout(function () {
        bar.clipTimer = null;
        if (document.body.contains(bar)) showBar(bar, bar.lit / n);
      }, bar.clipped + CLIP_HOLD - now + 20);
    }
  }

  /* The bars beside a fader: one, or two for left and right. */
  function buildMeter(group, key) {
    var meter = el('div', 'meter');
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
    bindMeter(group, key, function (levels) {
      bars.forEach(function (bar, n) {
        showBar(bar, levels.length ? levels[Math.min(n, levels.length - 1)] : 0);
      });
    });
    return meter;
  }

  /* The same levels as numbers, for the strip of the channel that is open:
   * percent of the meter's height, which is what the mixer sends. */
  function buildLevelText(group, key) {
    var out = el('div', 'level');
    bindMeter(group, key, function (levels) {
      out.textContent = (levels.length ? levels : [0]).map(function (v) {
        return (100 * Math.max(0, Math.min(1, v))).toFixed(1);
      }).join(' / ') + ' %';
    });
    return out;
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

  function buildFader(group, id, onValue, meterKey) {
    var f = el('div', 'fader');
    TICKS.forEach(function (db) {
      var t = el('div', 'tick' + (db === 0 ? ' zero' : '') + (db === 5 || db === -5 || db === -30 ? ' minor' : ''));
      t.style.setProperty('--p', faderNorm(db).toFixed(4));
      t.appendChild(el('span', null, db === 0 ? '0' : String(Math.abs(db))));
      f.appendChild(t);
    });
    f.appendChild(el('div', 'rail'));
    if (meterKey && S.metered[meterKey]) f.appendChild(buildMeter(group, meterKey));
    var cap = el('div', 'cap');
    f.appendChild(cap);
    bind(group, id, function (v) {
      f.style.setProperty('--v', v);
      if (onValue) onValue(v);
    });
    attachDrag(f, id, true, function () { return f.clientHeight - cap.offsetHeight; });
    return f;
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
  function buildPan(group, id) {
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

    if (ids.p != null) {
      strip.appendChild(buildPan(group, ids.p));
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
      strip.appendChild(buildFader(group, ids.f, function (v) { db.textContent = fmt(fc, v); }, ch.key));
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
    var sel = $('mixes').querySelector('.sel');
    if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }

  function renderBanks() {
    var bar = $('banks');
    bar.textContent = '';
    var strips = $('strips').querySelectorAll('.strip');
    var titles = {};
    S.layout.groups.forEach(function (g) { titles[g.key] = g.title; });
    var seen = {};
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
      if (label) bar.appendChild(bankButton(label, s));
    }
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

  // ------------------------------------------------------------ detail panel

  function openDetail(key) {
    S.detail = key;
    S.detailTab = 0;
    renderDetail();
    $('detail').hidden = false;
  }

  function closeDetail() {
    S.detail = null;
    unbind('detail');
    $('detail').hidden = true;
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
  }

  function onInit(d) {
    S.status = d.status;
    S.metered = d.metered || {};
    if (d.meter && d.meter.segments > 0) S.meter = d.meter;
    S.meters = d.meters || {};
    if (d.layout) {
      S.layout = d.layout;
      S.values = d.values || {};
      held = {};
      render();
    } else {
      setMeters(S.meters);              // the strips stay as they are, their meters do not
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

  $('detailClose').addEventListener('click', closeDetail);
  $('bannerBtn').addEventListener('click', reloadFromMixer);
  $('status').addEventListener('click', function () { fillInfo(); loadDetails(); $('info').hidden = false; });
  $('infoClose').addEventListener('click', function () { $('info').hidden = true; });
  $('infoReload').addEventListener('click', function () { reloadFromMixer(); $('info').hidden = true; });
  $('info').addEventListener('click', function (e) { if (e.target === $('info')) $('info').hidden = true; });
  document.addEventListener('gesturestart', function (e) { e.preventDefault(); });   // no pinch zoom on iOS

  updateStatus();
  connect();
})();
