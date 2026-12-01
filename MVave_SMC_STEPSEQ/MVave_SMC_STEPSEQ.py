# Push-style step sequencer for the M-Vave SMC-PAD.
#
# The 16 pads edit the 16th notes of one drum lane in the selected MIDI clip,
# with LED feedback and a playhead that chases the clip. A second view turns the
# grid into four lanes by four steps, so a kick/clap/hat/open-hat groove is
# readable at a glance.
#
# Three properties hold everything else together:
#
#   The clip is the only state. The script stores no pattern. Steps are read
#   from and written to the bound MIDI clip through the Live API, which is what
#   makes Ctrl+Z undo a step edit, makes saving the set save the pattern, and
#   makes a note drawn with the mouse light up on the pads. Live's own playback
#   provides the timing -- this script never plays a note.
#
#   One write path. Both views funnel into toggle_step(). A view is a
#   coordinate mapping and a render function, nothing more.
#
#   Listeners drive rendering, not the input handler. Pressing a pad writes to
#   the clip and returns; the clip's notes listener fires and redraws. That is
#   why a mouse edit and a pad press produce identical LED updates, and it is
#   why nothing here writes to the clip during a render -- the listener would
#   feed itself.
#
# Every hardware number is in MIDI_Map.py. There are none in this file.

from __future__ import with_statement

import math
import re
import sys
import traceback

import Live
from _Framework.ControlSurface import ControlSurface

from .MIDI_Map import *


VIEW_FOCUS = 0
VIEW_OVERVIEW = 1

KNOB_CCS = (CC_LANE, CC_VELOCITY, CC_LENGTH, CC_SPARE)

# Clip properties whose change has to redraw the grid even though no note moved.
LOOP_PROPERTIES = ('loop_start', 'loop_end')

# How far the MOD + arrow lane picker can travel, as a bank index either side of
# LANE_SELECT_BASE. Derived so the clamped base reaches both 0 and 112 -- i.e.
# every pitch 0-127 is selectable -- whatever LANE_SELECT_BASE is set to.
# The extra index at each end exists to overshoot onto the 0 and 112 stops. When
# the series already lands on a stop -- any LANE_SELECT_BASE that is a multiple
# of 16 -- overshooting would derive the same base twice and the first arrow
# press off that stop would do nothing, so it is only added when needed.
LANE_BANK_MIN = -(LANE_SELECT_BASE // 16) - (1 if LANE_SELECT_BASE % 16 else 0)
LANE_BANK_MAX = ((112 - LANE_SELECT_BASE) // 16
                 + (1 if (112 - LANE_SELECT_BASE) % 16 else 0))


def _tell_knobs(midi_bytes):
    # Hands MVave_SMC_KNOBS each message, so a press from another preset's
    # layout makes it check for a switch at once (its LAYOUTS_BY_NOTE).
    # Optional: a dict lookup when the knobs script isn't loaded.
    module = sys.modules.get('MVave_SMC_KNOBS.MVave_SMC_KNOBS')
    if module is None:
        return
    for knobs in getattr(module.MVave_SMC_KNOBS, '_active_instances', None) or ():
        knobs.port3_message(midi_bytes)


def _clamp(value, low, high):
    return max(low, min(value, high))


def decode_relative(value, mode):
    """One encoder click -> a signed number of steps.

    The two schemes are mutually ambiguous -- a value of 63 is +63 under 'twos'
    and -1 under 'centre' -- so which one is in use has to be configured rather
    than detected. See KNOB_MODE in MIDI_Map.py.
    """
    if mode == 'twos':
        return value if value < 64 else value - 128
    return value - 64


def lane_for_pad(pad_index, base=LANE_SELECT_BASE):
    """MOD + pad -> a drum-rack pitch.

    A Live drum rack ascends bottom-up: the lowest note sits bottom-left and the
    pitch climbs left to right, then upward. The pads are indexed top-left
    first, so the row is flipped and the layout on the controller matches the
    rack on screen.
    """
    row, col = divmod(pad_index, 4)
    return base + (3 - row) * 4 + col


NOTE_NAMES = ('C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B')


def note_name(pitch):
    """Live's spelling of a pitch: 36 is C1, 60 is C3."""
    return '%s%d' % (NOTE_NAMES[pitch % 12], pitch // 12 - 2)


def drum_color(pitch, name=''):
    """What colour a drum's steps light: its kind from the pad name, else GM.

    A non-empty name decides on its own -- a pad called "Bongo" on pitch 36 is
    a tom, not a kick -- because the name is what the user sees in the rack.
    The General MIDI map only stands in when there is no name to go on.
    A key of three letters or more matches where a word starts, running on
    into the next words, so Live's 909 kit's "Bass Drum" is a kick and
    "Rimshot" a snare, but "Shatter" is no hat and "Perc Atom" no tom.
    """
    if name:
        words = [w for w in re.split('[^a-z0-9]+', name.lower()) if w]
        # Each word with the rest of the name run on behind it.
        tails = [''.join(words[i:]) for i in range(len(words))]
        for kind, color, keys, pitches in DRUM_KINDS:
            for key in keys:
                if key in words or (len(key) >= 3 and any(
                        tail.startswith(key) for tail in tails)):
                    return color
        return COLOR_DRUM_OTHER
    for kind, color, keys, pitches in DRUM_KINDS:
        if pitch in pitches:
            return color
    return COLOR_DRUM_OTHER


def step_at(time, loop_start, step_length=STEP):
    """Which step index a time in clip beats falls in.

    Floor, not round. remove_notes_extended() clears the half-open window
    [t, t + STEP), so flooring is what makes "this pad is lit" and "pressing
    this pad clears it" agree about a note that is slightly off the grid: a note
    nudged to a 32nd lights the step whose window contains it, and that step
    erases it. Rounding to nearest would light a step whose window does not.
    """
    return int(math.floor((time - loop_start) / step_length + 1e-9))


def _guarded(where):
    """Keep an exception inside a Live callback from killing the script.

    An uncaught exception in a listener or in receive_midi disables the whole
    Remote Script until Live is restarted, and nothing in the UI says so -- the
    controller simply stops responding. Log.txt is the only place it can be
    seen, so every entry point Live can call is wrapped.
    """
    def decorate(method):
        def wrapper(self, *args, **kwargs):
            try:
                return method(self, *args, **kwargs)
            except Exception:
                self._log_exception(where)
        wrapper.__name__ = method.__name__
        wrapper.__doc__ = method.__doc__
        return wrapper
    return decorate


class MVave_SMC_STEPSEQ(ControlSurface):
    __doc__ = " Push-style step sequencer for the M-Vave SMC-PAD "

    # Mirrors MVave_SMC_PAD's pattern, for the same reason: a sibling script
    # that owns a different port of this controller needs a way to find this
    # instance. See handle_encoder_cc().
    _active_instances = []

    def __init__(self, c_instance):
        # Plain attributes before ControlSurface.__init__, because Live can call
        # refresh_state() the moment it returns and it must not find a
        # half-built object. Nothing here touches the Live API.
        self._ready = False
        self._clip = None
        # True while another preset is on the controller (MVave_SMC_KNOBS
        # says so). The sequencer then keeps its clip however the selection
        # moves, so playing preset 3 on another track and coming back finds
        # the pattern still on the pads.
        self._pinned = False
        self._bound_label = None                # what the log last said is bound
        self._rack_label = None                 # and which Drum Rack it found
        self._view = VIEW_FOCUS
        self._lane = DEFAULT_LANE
        self._bank = 0
        self._lane_window = DEFAULT_LANE
        self._page = 0
        self._mod = False
        self._view_held = False                 # VIEW is also a modifier
        self._view_combo = False                # an arrow was used while held
        self._follow = FOLLOW_PLAYHEAD
        # Clamped exactly as _lane_base_by derives it at bank 0, so the two
        # cannot start out of step. Writing the raw constant here put every
        # LANE_SELECT_BASE above 112 outside the range the derivation below
        # guarantees, and MOD + pad then selected pitches past 127.
        self._lane_base = _clamp(LANE_SELECT_BASE, 0, 112)
        self._lane_bank = 0                     # MOD + arrow moves this, not the base
        self._paint_velocity = PAINT_VELOCITY
        self._velocity_setting = None           # the device's, 0-3, once known
        self._btn_led = {}                      # what each button was last told
        self._lane_arrows = (False, False)      # MOD + '<' / '>' would move
        self._picker_hits = {}                  # MOD held: step -> pads it plays
        self._picker_flash = {}                 # MOD held: pad -> flash colour
        self._grid = [COLOR_STEP_OFF] * 16      # what the clip says
        self._on = [False] * 16                 # which of those hold a note
        self._led = [None] * 16                 # what the device was last told
        self._playhead = None
        self._unhandled = set()
        self._exceptions_logged = set()
        self._logged_no_extended = False
        self._missing_listeners = []
        self._pads = {}
        for index, note in enumerate(PAD_NOTES):
            self._pads[note] = index
        for index, note in enumerate(PAD_NOTES_B):
            self._pads[note] = index
        self._buttons = tuple(n for n in (BTN_PLAY, BTN_VIEW, BTN_MOD,
                                          BTN_LEFT, BTN_RIGHT)
                                if n is not None and n >= 0)

        ControlSurface.__init__(self, c_instance)
        with self.component_guard():
            self._attach_song_listeners()
        self._ready = True
        if self not in MVave_SMC_STEPSEQ._active_instances:
            MVave_SMC_STEPSEQ._active_instances.append(self)
        # No explicit blank-the-grid pass here. The LED cache starts empty, so
        # the render below writes all sixteen pads once -- including the ones
        # that end up off, which clears whatever the previous preset or script
        # left lit. Blanking first would double that to 32 messages back to
        # back, which is the shape of write this device's input buffer does not
        # survive (HARDWARE.md 3.5).
        # Logged before the first bind, not after: if binding throws, this
        # line is the difference between "the script loaded and then something
        # went wrong" and no evidence at all that it ran.
        self._log('loaded. pads ch %d notes %s, buttons ch %d notes %s.'
                  % (PAD_CHANNEL + 1, _span(PAD_NOTES),
                     BUTTON_CHANNEL + 1, _span(self._buttons)))
        self._rebind()

    def disconnect(self):
        self._detach_song_listeners()
        self._detach_clip()
        self._all_leds_off()
        if self in MVave_SMC_STEPSEQ._active_instances:
            MVave_SMC_STEPSEQ._active_instances.remove(self)
        self._ready = False
        ControlSurface.disconnect(self)

    def refresh_state(self):
        # Called when Live enables the surface. The device may have been
        # repowered or switched presets since the last render, so the LED cache
        # is worthless -- drop it and repaint everything.
        ControlSurface.refresh_state(self)
        if not self._ready:
            return
        try:
            self._led = [None] * 16
            self._btn_led = {}      # the buttons went dark with the pads
            self._render()
        except Exception:
            # The only Live-called entry point that reads the clip without a
            # guard. If the bound clip died before Live re-enabled the surface,
            # the first attribute access raises straight into Live and takes
            # the script down until a restart.
            self._log_exception('refresh_state')

    # ------------------------------------------------------------------- midi

    def build_midi_map(self, midi_map_handle):
        # Forwarding sends these messages to receive_midi() instead of to a
        # track, which is what keeps a pad press from playing an instrument.
        ControlSurface.build_midi_map(self, midi_map_handle)
        handle = self._c_instance.handle()
        for note in self._pads:
            Live.MidiMap.forward_midi_note(handle, midi_map_handle,
                                           PAD_CHANNEL, note)
        for number in self._buttons:
            if BUTTON_IS_CC:
                Live.MidiMap.forward_midi_cc(handle, midi_map_handle,
                                             BUTTON_CHANNEL, number)
            else:
                Live.MidiMap.forward_midi_note(handle, midi_map_handle,
                                               BUTTON_CHANNEL, number)
        for cc in KNOB_CCS:
            Live.MidiMap.forward_midi_cc(handle, midi_map_handle,
                                         KNOB_CHANNEL, cc)

    def receive_midi(self, midi_bytes):
        try:
            _tell_knobs(midi_bytes)
            if self._dispatch(midi_bytes):
                return
        except Exception:
            self._log_exception('receive_midi')
            return
        # Whatever this script does not own goes back to the framework.
        # Swallowing it is one of this repo's documented silent failures --
        # see FINDINGS.md, "Failures that are silent by construction".
        ControlSurface.receive_midi(self, midi_bytes)

    def _dispatch(self, midi_bytes):
        if len(midi_bytes) != 3:
            return False
        status, data1, data2 = midi_bytes[0], midi_bytes[1], midi_bytes[2]
        kind = status & 0xF0
        channel = status & 0x0F
        if LOG_MIDI:
            self._log('midi %02X %d %d' % (status, data1, data2))

        if kind == 0x90 or kind == 0x80:
            # This device releases with note-on velocity 0 rather than a real
            # note-off (HARDWARE.md 2.2). Both forms are accepted anyway.
            pressed = (kind == 0x90 and data2 > 0)
            if channel == PAD_CHANNEL and data1 in self._pads:
                # data2 is the strike velocity on a press, 0 on a release.
                self._on_pad(self._pads[data1], pressed, data2)
                return True
            if (not BUTTON_IS_CC and channel == BUTTON_CHANNEL
                    and data1 in self._buttons):
                self._on_button(data1, pressed)
                return True
        elif kind == 0xB0:
            if (BUTTON_IS_CC and channel == BUTTON_CHANNEL
                    and data1 in self._buttons):
                self._on_button(data1, data2 > 0)
                return True
            if channel == KNOB_CHANNEL and data1 in KNOB_CCS:
                self._on_cc(data1, data2)
                return True

        self._log_unhandled(status, data1, data2)
        return False

    def handle_encoder_cc(self, cc, value):
        """Entry point for a sibling script that owns the encoder port.

        The pads and the encoders arrive on different MIDI ports and a Remote
        Script gets exactly one input port (HARDWARE.md 1.1), so unless the
        sequencer preset can move the encoder CCs onto the pad port, the knobs
        can only reach this script second-hand. MVave_SMC_KNOBS already does the
        same trick in the other direction, reaching into
        MVave_SMC_PAD._active_instances to move the session box.

        Nothing in this repo calls this yet. It exists so that "the knobs turned
        out to be on the wrong port" is a ten-line addition to the encoder
        script rather than a redesign of this one.
        """
        try:
            self._on_cc(cc, value)
        except Exception:
            self._log_exception('handle_encoder_cc')

    # ---------------------------------------------------------------- binding

    def _attach_song_listeners(self):
        view = self.song().view
        if not view.selected_track_has_listener(self._on_selection_changed):
            view.add_selected_track_listener(self._on_selection_changed)
        if not view.detail_clip_has_listener(self._on_selection_changed):
            view.add_detail_clip_listener(self._on_selection_changed)
        # With no launchable clip, play shows the transport: started from the
        # mouse or another controller, it must still light.
        song = self.song()
        if not song.is_playing_has_listener(self._on_transport):
            song.add_is_playing_listener(self._on_transport)

    def _detach_song_listeners(self):
        try:
            view = self.song().view
        except Exception:
            return
        if view.selected_track_has_listener(self._on_selection_changed):
            view.remove_selected_track_listener(self._on_selection_changed)
        if view.detail_clip_has_listener(self._on_selection_changed):
            view.remove_detail_clip_listener(self._on_selection_changed)
        song = self.song()
        if song.is_playing_has_listener(self._on_transport):
            song.remove_is_playing_listener(self._on_transport)

    @_guarded('transport listener')
    def _on_transport(self):
        # Only the button LEDs; off screen they wait for refresh_state.
        if not self._pinned:
            self._paint_buttons()

    @_guarded('selection listener')
    def _on_selection_changed(self):
        if self._pinned and self._clip_alive():
            return
        self._rebind()

    def _clip_alive(self):
        # A deleted clip raises on the first attribute read.
        if self._clip is None:
            return False
        try:
            self._clip.is_midi_clip
            return True
        except Exception:
            return False

    @_guarded('preset switch')
    def set_on_screen(self, on_screen):
        """Called by MVave_SMC_KNOBS when the controller switches to preset 2
        (True) or away from it (False). Away, the clip is pinned; back, the
        sequencer follows the selection again from the next change. A clip
        deleted while away is replaced by whatever is selected."""
        pinned = not on_screen
        changed = pinned != self._pinned
        if changed:
            # A button held through the switch sends its release on the other
            # preset's notes, so it never arrives here: let go of it now, or
            # MOD (the lane picker) or VIEW (arrows move devices) sticks.
            self._mod = False
            self._view_held = self._view_combo = False
            # Logged on a change only, with the clip it keeps, so Log.txt
            # shows why a click in Live did or did not move the sequencer.
            self._log('preset 2 %s' % ('away, holding %s' % _clip_label(self._clip)
                                       if pinned else 'up, following the selection'))
        self._pinned = pinned
        if on_screen and not self._clip_alive():
            self._rebind()
        elif on_screen and changed:
            # The pattern stays put; say so if Live now shows another clip,
            # so the pads and the screen disagreeing is not a surprise.
            try:
                selected = self.song().view.detail_clip
            except Exception:
                selected = None
            if selected is not None and selected is not self._clip:
                self._message('Steps: still on %s (select a clip to switch)'
                              % _clip_label(self._clip))

    @_guarded('velocity setting')
    def set_velocity_setting(self, setting, quiet=False):
        """Called by MVave_SMC_KNOBS when the controller's VELOCITY setting
        changes, 0-3 for Shift + pad 9-12, and quietly (no message) with the
        one it starts on. New steps are written at its level; steps already in
        the clip keep theirs."""
        setting = _clamp(setting, 0, len(VELOCITY_LEVELS) - 1)
        if setting == self._velocity_setting:
            return
        self._velocity_setting = setting
        self._paint_velocity = VELOCITY_LEVELS[setting]
        if not self._pinned and not quiet:
            self._message('Steps: velocity %d (VELOCITY %d)'
                          % (self._paint_velocity, setting + 1))

    def _detach_clip(self):
        clip = self._clip
        self._clip = None
        self._playhead = None
        if clip is None:
            return
        # Guarded as a block, not per call: if the clip was deleted rather than
        # deselected, the object is dead and the first attribute access raises.
        # Live drops a dead object's listeners itself, so there is nothing left
        # to clean up in that case.
        try:
            if clip.notes_has_listener(self._on_notes_changed):
                clip.remove_notes_listener(self._on_notes_changed)
            if clip.playing_position_has_listener(self._on_playhead):
                clip.remove_playing_position_listener(self._on_playhead)
            if clip.playing_status_has_listener(self._on_play_status):
                clip.remove_playing_status_listener(self._on_play_status)
            self._detach_loop_listeners(clip)
        except Exception:
            pass

    @_guarded('rebind')
    def _rebind(self, candidate=None):
        # candidate: a clip just made or picked up from a pad press; otherwise
        # the selected clip.
        self._detach_clip()
        clip = None
        try:
            if candidate is None:
                candidate = self.song().view.detail_clip
            if candidate is not None and candidate.is_midi_clip:
                clip = candidate
        except Exception:
            clip = None

        if clip is not None and not hasattr(clip, 'get_notes_extended'):
            # Live 10 and older. Announce it rather than rendering an empty
            # grid forever and leaving the user to guess.
            # Latched: _rebind() is reached from a listener registered on both
            # selected_track and detail_clip, so one click can call it twice.
            # On the Live 10 host this line exists to warn, clicking around --
            # the user's first response to "the pads do nothing" -- is exactly
            # what would bury it.
            if not self._logged_no_extended:
                self._logged_no_extended = True
                self._log('this Live has no get_notes_extended() -- Live 11 or '
                          'newer is required. Running with no clip bound.')
            clip = None

        if clip is not None:
            clip.add_notes_listener(self._on_notes_changed)
            clip.add_playing_position_listener(self._on_playhead)
            clip.add_playing_status_listener(self._on_play_status)
            self._attach_loop_listeners(clip)
        self._clip = clip
        label = _clip_label(clip)
        if label != self._bound_label:
            self._bound_label = label
            self._log('clip -> %s' % label)
        self._clamp_pages()
        self._render()

    def _attach_loop_listeners(self, clip):
        """Watch the loop brace, so a mouse drag is not invisible.

        Dragging the brace changes no note, so the notes listener stays silent.
        Without this the grid keeps showing a page the loop no longer has, and
        every pad on it is refused by toggle_step without writing anything --
        which means the notes listener never fires either, and the stale page
        stays lit until some unrelated event happens to call _clamp_pages().

        Probed rather than assumed, the same way the pad script probes its
        clip-slot setters: on a Live whose Clip does not expose these, the cost
        is the stale grid described above, not a dead script.
        """
        for name in LOOP_PROPERTIES:
            adder = getattr(clip, 'add_%s_listener' % name, None)
            if adder is None:
                if name not in self._missing_listeners:
                    self._missing_listeners.append(name)
                    self._log('clip has no add_%s_listener() -- the grid will '
                              'not follow the loop brace' % name)
                continue
            adder(self._on_loop_changed)

    def _detach_loop_listeners(self, clip):
        for name in LOOP_PROPERTIES:
            has = getattr(clip, '%s_has_listener' % name, None)
            remover = getattr(clip, 'remove_%s_listener' % name, None)
            if has is None or remover is None:
                continue
            if has(self._on_loop_changed):
                remover(self._on_loop_changed)

    @_guarded('loop listener')
    def _on_loop_changed(self):
        # The brace moved: the visible page may now be past the end of the loop,
        # and the steps beyond it have to go dark.
        self._clamp_pages()
        # So may the playhead, which _on_playhead re-checks only when the step
        # moves. Dropped as it would drop a playhead leaving the loop.
        if self._playhead is not None and self._playhead >= self._step_count():
            self._playhead = None
            self._follow = FOLLOW_PLAYHEAD
        self._render()

    # ------------------------------------------------------------ write path

    def toggle_step(self, pitch, step_index, velocity=None):
        """Add or remove one 16th note. The only place the clip is written.

        velocity is the strike force when the pads are velocity-sensitive;
        None falls back to the painted default.
        """
        clip = self._clip
        if clip is None or not 0 <= pitch <= 127:
            return
        if not 0 <= step_index < STEPS_MAX:
            return
        if step_index >= self._step_count():
            # v1 edits inside the loop only. Asking _step_count() rather than
            # comparing times is what keeps this in step with the render: both
            # sides now call the same step in or out of the loop, so "this pad
            # is lit" and "pressing this pad clears it" cannot disagree.
            return
        time = clip.loop_start + step_index * STEP
        existing = clip.get_notes_extended(pitch, 1, time, STEP)
        added = not len(existing)
        if not added:
            clip.remove_notes_extended(pitch, 1, time, STEP)
        else:
            spec = Live.Clip.MidiNoteSpecification(
                pitch=pitch, start_time=time, duration=STEP,
                velocity=(velocity or self._paint_velocity), mute=False)
            clip.add_new_notes((spec,))
        if SHOW_STEP_MESSAGES:
            self._message('%s step %d/%d %s'
                          % (self._lane_label(pitch), step_index + 1,
                             self._step_count(), 'on' if added else 'off'))
        # Deliberately no render. The clip's notes listener fires on the change
        # and renders -- the same path a mouse edit or a Ctrl+Z takes, so all
        # three produce identical LEDs. Rendering here would double the work and
        # invite a write-render-write loop.

    # ------------------------------------------------------------------ input

    def _on_pad(self, index, pressed, velocity=None):
        if not pressed:
            return
        if self._mod:
            self._select_lane(lane_for_pad(index, self._lane_base))
            return
        # Push-style: how hard you hit the pad becomes the step's velocity.
        # None when the caller has none to offer -- the self-test, and the
        # sibling-script entry point -- in which case the knob/default stands.
        # The device's VELOCITY setting, once known, stands instead.
        strike = velocity if (USE_STRIKE_VELOCITY and velocity
                              and self._velocity_setting is None) else None
        if self._clip is None and not self._make_clip():
            return
        if self._view == VIEW_FOCUS:
            self.toggle_step(self._lane, self._bank * 16 + index, strike)
        else:
            row, col = divmod(index, 4)
            self.toggle_step(self._lane_window + (3 - row), self._page * 4 + col,
                             strike)

    def _make_clip(self):
        """A step pad pressed with no clip bound: bind the selected track's
        highlighted slot's MIDI clip, making an empty one there first if the
        slot is empty. True if a clip is now bound.

        Mirrors preset 1's empty pad, which mirrors a double-click on the slot:
        selected, clip view open, not launched -- play launches it.
        """
        if NEW_CLIP_BARS <= 0:
            return False
        song = self.song()
        track = song.view.selected_track
        slot = getattr(song.view, 'highlighted_clip_slot', None)
        if (slot is None or not getattr(track, 'has_midi_input', False)
                or getattr(track, 'is_foldable', False)):
            self._message('Steps: select a MIDI track to make a clip')
            return False
        made = False
        if slot.has_clip:
            clip = slot.clip
            if not clip.is_midi_clip:
                self._message('Steps: that slot holds an audio clip')
                return False
        else:
            beats_per_bar = (song.signature_numerator * 4.0
                             / song.signature_denominator)
            try:
                slot.create_clip(NEW_CLIP_BARS * beats_per_bar)
            except Exception:
                # A frozen track refuses, and so does anything else Live
                # will not put a clip on.
                self._message('Steps: Live would not make a clip here')
                return False
            clip = slot.clip
            made = True
        # Selecting it fires the detail_clip listener, which binds it. Bound
        # directly as well, in case Live defers that listener.
        song.view.detail_clip = clip
        if self._clip is not clip:
            self._rebind(clip)
        try:
            self.application().view.show_view('Detail/Clip')
        except Exception:
            pass
        if self._clip is not clip:
            return False
        self._log('%s %s' % ('made' if made else 'picked up',
                             _clip_label(clip)))
        if made:
            self._message('Steps: new %d-bar clip on "%s"'
                          % (NEW_CLIP_BARS, getattr(track, 'name', '?')))
        return True

    def _on_button(self, number, pressed):
        if number == BTN_MOD:
            # Held, the pads show the lane picker; released, the steps again.
            self._mod = pressed
            if pressed:
                self._show_lane()
            self._render()              # also lights MOD while held
            return
        if number == BTN_VIEW:
            # Toggles on release, not press, because VIEW + arrow moves between
            # devices and that press must not also flip the grid.
            if pressed:
                self._view_held, self._view_combo = True, False
            elif self._view_held:
                self._view_held = False
                if not self._view_combo:
                    self._toggle_view()
            # With MOD held, VIEW switches the arrows between clip length and
            # lane bank, so their LEDs change with it.
            self._paint_buttons()
            return
        if not pressed:
            return
        if number == BTN_PLAY:
            # MOD + play is the way to stop everything, now that play on its
            # own launches the clip.
            if self._mod:
                self._toggle_transport()
            else:
                self._toggle_clip()
        elif number == BTN_LEFT:
            # Held MOD turns the arrows into a lane-bank control, because
            # MOD + pad only reaches the 16 pitches from _lane_base and a drum
            # rack has more rows than that.
            self._arrow(-1)
        elif number == BTN_RIGHT:
            self._arrow(1)

    def _arrow(self, delta):
        if self._mod and self._view_held:
            self._view_combo = True
            self._lane_base_by(16 * delta)
        elif self._mod:
            self._length_by(delta)
        elif self._view_held:
            self._view_combo = True
            self._device_by(delta)
        else:
            self._page_by(delta)

    def _on_cc(self, cc, value):
        delta = decode_relative(value, KNOB_MODE)
        if delta == 0:
            return
        if cc == CC_LANE:
            if self._view == VIEW_FOCUS:
                self._lane = _clamp(self._lane + delta, 0, 127)
            else:
                self._lane_window = _clamp(self._lane_window + delta, 0, 124)
            self._render()
        elif cc == CC_VELOCITY:
            self._paint_velocity = _clamp(self._paint_velocity + delta, 1, 127)
        elif cc == CC_LENGTH:
            self._set_length(self._loop_steps() + delta)
        elif cc == CC_SPARE:
            pass                            # reserved: nudge/swing later

    def _select_lane(self, pitch):
        self._lane = pitch
        self._select_drum_pad(pitch)
        if self._view == VIEW_OVERVIEW:
            # Otherwise the press has no visible effect: put the chosen lane on
            # the bottom row of the window.
            self._lane_window = _clamp(pitch, 0, 124)
        self._show_lane()
        self._render()

    def _drum_rack(self):
        """The first Drum Rack on the bound clip's track, or None.

        The clip's track, not the selected one: the clip keeps playing and
        stays on the pads while you work on another track, and its drums are
        what the colours and the picker describe. A kit inside an Instrument
        or Audio Effect Rack is found too, which is how many Live packs ship.
        """
        track = _clip_track(self._clip)
        rack = None
        try:
            if track is None:
                track = self.song().view.selected_track
            rack = _find_drum_rack(track.devices)
        except Exception:
            pass
        label = ('"%s" on track "%s"' % (rack.name, getattr(track, 'name', '?'))
                 if rack is not None else
                 'none on track "%s"' % getattr(track, 'name', '?'))
        if label != self._rack_label:
            # On a change only: this runs on every render.
            self._rack_label = label
            self._log('drum rack -> %s' % label)
        return rack

    def _drum_pads(self):
        """The first Drum Rack's 128 pads, read once, or None without a rack.

        Every read of rack.drum_pads builds all 128 pads afresh, so a render
        reads them here once and hands the list down. Asking the rack per
        pitch cost ~175 reads, ~22,000 pads, on a single MOD press.
        """
        rack = self._drum_rack()
        if rack is None:
            return None
        try:
            return rack.drum_pads
        except Exception:
            return None

    def _show_lane(self):
        """Name the current lane and the picker's range in Live's status bar.

        The pads can only show the lane while MOD is held, and only when it
        sits in the picker's current 16; the status bar says it either way.
        """
        text = 'Lane %s (%d)' % (note_name(self._lane), self._lane)
        name = self._drum_name(self._lane)
        if name:
            text += ' %s' % name
        base = self._lane_base
        text += '  -  MOD + pad picks %s-%s' % (note_name(base),
                                               note_name(base + 15))
        self._message(text)

    def _drum_name(self, pitch):
        """The Drum Rack pad's name for a pitch, or '' without one."""
        rack = self._drum_rack()
        if rack is None:
            return ''
        try:
            return getattr(rack.drum_pads[pitch], 'name', '') or ''
        except Exception:
            return ''

    def _lane_label(self, pitch):
        """'Kick (C1)' on a Drum Rack, plain 'C1' anywhere else."""
        name = self._drum_name(pitch)
        if name:
            return '%s (%s)' % (name, note_name(pitch))
        return note_name(pitch)

    def _show_page(self):
        """Say which steps the pads are showing, in the status bar.

        The pads cannot say it themselves: page 1 and page 3 of a 64-step loop
        look the same unless you know the pattern.
        """
        if not SHOW_PAGE_MESSAGES or self._clip is None or self._mod:
            return
        total = self._step_count()
        last = max(0, total - 1)
        if self._view == VIEW_FOCUS:
            first = self._bank * 16
            text = 'Steps %d-%d of %d  -  page %d/%d  -  %s' % (
                first + 1, min(first + 16, total), total,
                self._bank + 1, last // 16 + 1, self._lane_label(self._lane))
        else:
            first = self._page * 4
            text = 'Overview  -  steps %d-%d of %d  -  lanes %s-%s' % (
                first + 1, min(first + 4, total), total,
                note_name(self._lane_window),
                note_name(min(self._lane_window + 3, 127)))
        self._message(text)

    def _message(self, text):
        """Live's status bar, at the bottom of the window."""
        try:
            self.show_message(text)
        except Exception:
            self._log_exception('show message')

    def _select_drum_pad(self, pitch):
        """Show the picked drum's pad in the track's Drum Rack.

        That is what puts the drum on VIEW + arrow's device list, so picking
        the Hi Tom and pressing VIEW + '>' reaches the Hi Tom's own device.
        """
        rack = self._drum_rack()
        if rack is None:
            return
        try:
            rack.view.selected_drum_pad = rack.drum_pads[pitch]
        except Exception:
            self._log_exception('select drum pad')

    def _device_list(self):
        """The selected track's devices in order, with the selected drum's
        devices right after their Drum Rack, as Live draws them."""
        found = []

        def walk(devices):
            for device in devices:
                found.append(device)
                if getattr(device, 'can_have_drum_pads', False):
                    pad = device.view.selected_drum_pad
                    for chain in (pad.chains if pad is not None else ()):
                        walk(chain.devices)

        walk(self.song().view.selected_track.devices)
        return found

    def _device_by(self, delta):
        """VIEW + arrow: move the blue hand, which the knobs follow."""
        try:
            devices = self._device_list()
            if not devices:
                return
            current = self.song().view.selected_track.view.selected_device
            index = -1
            for i, device in enumerate(devices):
                if device == current:
                    index = i
                    break
            if index < 0:
                index = 0
            else:
                index = _clamp(index + delta, 0, len(devices) - 1)
            self.song().view.select_device(devices[index])
        except Exception:
            self._log_exception('select device')

    def _toggle_view(self):
        # Keep the musical position across the switch rather than jumping back
        # to the start: a focus bank is 16 steps, an overview page is 4.
        if self._view == VIEW_FOCUS:
            self._view = VIEW_OVERVIEW
            self._page = self._bank * 4
        else:
            self._view = VIEW_FOCUS
            self._bank = self._page // 4
        self._clamp_pages()
        self._render()
        self._show_page()

    def _lane_base_by(self, delta):
        """Move the MOD + pad lane picker up or down a bank of 16 pitches.

        The bank INDEX is the state and the base is derived from it, because
        the two obvious implementations each lose something. Clamping the base
        directly knocks it off the 16-pitch series it started on -- 36, 20, 4,
        then 0 -- and strands it on 0+16k, where the default drum-rack bank at
        36 is gone. Refusing an out-of-range move keeps the series but puts
        pitches 0-3 and 116-127 permanently out of reach, and MOD + pad is the
        only lane control this hardware can offer. Moving the index and
        clamping the derived base keeps both: the end stops are pitch 0 and
        112, and stepping back off either stop returns to the original series.

        With a Drum Rack on the track, a bank holding no sound, no note and not
        the current lane is skipped, and past the last one the arrow stops: an
        all-dark picker looked broken, and steps on an empty pad play nothing.
        """
        step = 1 if delta > 0 else -1
        pads = self._drum_pads()
        found = self._next_lane_bank(step, pads)
        if found is None:
            if pads is not None:
                edge = self._lane_base + 15 if step > 0 else self._lane_base
                self._message('No more drums %s %s'
                              % ('above' if step > 0 else 'below',
                                 note_name(edge)))
            return
        self._lane_bank, self._lane_base = found
        self._show_lane()
        self._render()

    def _next_lane_bank(self, step, pads):
        """(bank, base) that MOD + arrow would move to, or None at the end.

        Shared by the move itself and the arrow LEDs, so a lit arrow is always
        one that moves. `pads` is _drum_pads(): None means no Drum Rack.
        """
        bank = self._lane_bank
        while True:
            following = _clamp(bank + step, LANE_BANK_MIN, LANE_BANK_MAX)
            if following == bank:
                return None
            bank = following
            base = _clamp(LANE_SELECT_BASE + 16 * bank, 0, 112)
            if pads is None or self._bank_has_drums(pads, base):
                return bank, base

    def _bank_has_drums(self, pads, base):
        """Would the picker at `base` show anything: a sound, a note, the lane?"""
        if base <= self._lane < base + 16:
            return True
        for pitch in range(base, base + 16):
            if self._pad_loaded(pads, pitch):
                return True
        clip = self._clip
        if clip is None:
            return False
        try:
            return bool(len(clip.get_notes_extended(
                base, 16, clip.loop_start, clip.loop_end - clip.loop_start)))
        except Exception:
            return False

    def _page_by(self, delta):
        # Manual paging stops the chase -- otherwise the next audio buffer yanks
        # the view back and the button looks broken.
        self._follow = False
        if self._view == VIEW_FOCUS:
            self._bank = self._bank + delta
        else:
            self._page = self._page + delta
        self._clamp_pages()
        # ...but page back onto the playhead and you have caught up with the
        # music, so resume. Without this the only way to re-arm following is to
        # stop the transport, which is the one thing you do not want to do while
        # playing -- paging away became a mode you could not leave.
        if self._playhead is not None and self._pads_for_step(self._playhead):
            self._follow = FOLLOW_PLAYHEAD
        self._render()
        self._show_page()

    def _launchable_clip(self):
        """The bound clip if play can launch it, else None.

        Only a Session clip can be fired. An Arrangement clip selected in the
        detail view has no slot to launch from, so play falls back to the
        transport for it, the same as with no clip at all.
        """
        clip = self._clip
        if clip is None or getattr(clip, 'is_arrangement_clip', False):
            return None
        return clip

    def _toggle_clip(self):
        """Play launches the clip on the pads; pressed again, stops it.

        fire() honours the launch quantisation and starts the transport if it
        is stopped, which is what the mouse does on the clip's launch button.
        A queued launch counts as playing, so a second press cancels it.
        """
        clip = self._launchable_clip()
        if clip is None:
            self._toggle_transport()
            return
        if clip.is_playing or clip.is_triggered:
            clip.stop()
        else:
            clip.fire()
        self._paint_buttons()

    def _toggle_transport(self):
        song = self.song()
        if song.is_playing:
            song.stop_playing()
        else:
            song.start_playing()
        self._paint_buttons()

    def _loop_steps(self):
        """The loop's true length in steps, unclamped.

        _step_count() is the VIEW ceiling and stops at STEPS_MAX. Feeding that
        back to _set_length as if it were the current length turned one click
        into a truncation on any loop longer than STEPS_MAX steps: a 128-beat
        loop became 64, in either direction, silently, dragging the clip's end
        marker in with it.
        """
        clip = self._clip
        if clip is None:
            return 0
        return max(0, step_at(clip.loop_end - 1e-9, clip.loop_start) + 1)

    def _length_by(self, delta):
        """MOD + arrow: the clip's loop one bar (16 steps) shorter or longer.

        Snaps to whole bars, so a 20-step loop goes to 16 or 32. Never below
        one bar or past STEPS_MAX. Growing adds empty steps; nothing is copied.
        """
        target = self._length_target(delta)
        if target is None:
            if self._clip is not None:
                self._message('Clip is %s, the %s'
                              % (_bars(self._loop_steps()),
                                 'longest' if delta > 0 else 'shortest'))
            return
        self._set_length(target)
        self._message('Clip length %s (%d steps)' % (_bars(target), target))

    def _length_target(self, delta):
        """The loop length in steps MOD + arrow would set, or None if none."""
        if self._clip is None:
            return None
        steps = self._loop_steps()
        if delta > 0:
            target = (steps // 16 + 1) * 16
            return target if target <= STEPS_MAX else None
        target = ((steps - 1) // 16) * 16
        return target if target >= 16 else None

    def _set_length(self, steps):
        clip = self._clip
        if clip is None:
            return
        # Ceiling is the larger of the view limit and the loop's real length,
        # so the knob can shorten a long loop step by step but can never
        # shorten one merely because it is longer than the grid can show.
        end = clip.loop_start + _clamp(steps, 1, max(STEPS_MAX,
                                                     self._loop_steps())) * STEP
        try:
            # The end marker has to stay at or past the loop end at every
            # intermediate point, so growing moves the marker first and
            # shrinking moves the loop first.
            if end > clip.loop_end:
                if clip.end_marker < end:
                    clip.end_marker = end
                clip.loop_end = end
            else:
                clip.loop_end = end
                if clip.end_marker > end:
                    clip.end_marker = end
        except Exception:
            self._log_exception('set pattern length')
        self._clamp_pages()
        self._render()

    # --------------------------------------------------------------- geometry

    def _step_count(self):
        clip = self._clip
        if clip is None:
            return 0
        # Ceiling, expressed through the same floor the rest of the file uses.
        # round() disagrees with step_at() whenever the loop is not a whole
        # number of 16ths -- half of all lengths -- and because BOTH the render
        # gate and the write gate ask this function, they agreed with each other
        # and were wrong together: the last step went dark and refused to clear.
        return _clamp(step_at(clip.loop_end - 1e-9, clip.loop_start) + 1,
                      0, STEPS_MAX)

    def _clamp_pages(self):
        last = max(0, self._step_count() - 1)
        self._bank = _clamp(self._bank, 0, last // 16)
        self._page = _clamp(self._page, 0, last // 4)

    def _pads_for_step(self, step):
        """Which pads show a given step in the current view."""
        if self._view == VIEW_FOCUS:
            index = step - self._bank * 16
            return (index,) if 0 <= index < 16 else ()
        col = step - self._page * 4
        return (col, col + 4, col + 8, col + 12) if 0 <= col < 4 else ()

    def _empty_color(self, step):
        # Beat markers in focus only: an overview page is 4 steps, so its left
        # column is always a beat and a marker there would read as a lane.
        if (COLOR_STEP_DOWNBEAT and step % 4 == 0
                and self._view == VIEW_FOCUS):
            return COLOR_STEP_DOWNBEAT
        return COLOR_STEP_EMPTY

    # -------------------------------------------------------------- rendering

    @_guarded('notes listener')
    def _on_notes_changed(self):
        self._render()

    @_guarded('play status listener')
    def _on_play_status(self):
        # Launching or stopping a clip whose playhead was already off the grid
        # moves no step, so _on_playhead returns before repainting and the
        # play LED would miss a queued launch. Repaint the buttons directly.
        self._on_playhead()
        self._paint_buttons()

    @_guarded('playhead listener')
    def _on_playhead(self):
        clip = self._clip
        step = None
        previous = self._playhead
        if clip is not None and clip.is_playing:
            step = step_at(clip.playing_position, clip.loop_start)
            # Range-checked only when the step moved: this fires per audio
            # buffer, and an unchanged step passed the check when it was new.
            # A loop brace moved under it is _on_loop_changed's to catch.
            if step != previous and not 0 <= step < self._step_count():
                step = None
        if step == previous:
            # This listener fires per audio buffer. Only a step change is worth
            # any work, and _paint() below reads no clip data at all.
            return
        self._playhead = step
        if step is None:
            # Stopping restores following, so a manual page is temporary rather
            # than sticky and there is no mode to get stuck in.
            self._follow = FOLLOW_PLAYHEAD
        else:
            if (FOLLOW_RESUMES_ON_WRAP and not self._follow
                    and previous is not None and step < previous):
                # The step number went backwards, so the loop came round again.
                # Resume: paging away is a peek at one cycle, not a mode. Without
                # this the view stays stranded until you page back or stop.
                self._follow = FOLLOW_PLAYHEAD
        if self._pinned:
            # Another preset is up: its pads, not these. Painting each step
            # would only add LED writes the device does not show (HARDWARE.md
            # 3.5); refresh_state repaints everything on the way back.
            return
        if step is not None:
            if (self._follow and self._worth_following(step)
                    and self._scroll_to(step)):
                self._render()  # the window moved, so the whole grid is stale
                self._show_page()
                return
        self._paint()

    def _worth_following(self, step):
        """Is this step worth banking the whole view onto?

        A loop brace dragged off the grid leaves a final step with only a sliver
        of in-loop time. Chasing it banks the view there and back within a few
        tens of milliseconds, twice per cycle -- the burst of LED writes this
        device's input buffer does not survive (HARDWARE.md 3.5). The step is
        still lit, still writable and still reachable with the arrows; only the
        automatic scroll declines to jump for it.
        """
        clip = self._clip
        if clip is None:
            return False
        return (clip.loop_end - (clip.loop_start + step * STEP)) >= STEP / 2.0

    def _scroll_to(self, step):
        """Put `step` on the visible window. True if the window actually moved."""
        if self._view == VIEW_FOCUS:
            target = step // 16
            if target == self._bank:
                return False
            self._bank = target
        else:
            target = step // 4
            if target == self._page:
                return False
            self._page = target
        self._clamp_pages()
        return True

    def _render(self):
        self._refresh()
        self._paint()

    def _refresh(self):
        """Read the clip into the pad grid. The only place the clip is read."""
        self._grid = [COLOR_STEP_OFF] * 16
        self._on = [False] * 16
        clip = self._clip
        if self._mod:
            self._refresh_picker(clip)
            return
        if clip is None:
            if COLOR_NO_CLIP:
                self._grid[0] = COLOR_NO_CLIP
            return
        if self._view == VIEW_FOCUS:
            self._refresh_focus(clip)
        else:
            self._refresh_overview(clip)

    def _refresh_focus(self, clip):
        first = self._bank * 16
        total = self._step_count()
        for index in range(16):
            if first + index < total:
                self._grid[index] = self._empty_color(first + index)
        notes = clip.get_notes_extended(self._lane, 1,
                                        clip.loop_start + first * STEP,
                                        16 * STEP)
        color = self._lane_color(self._lane, self._drum_pads())
        for note in notes:
            index = step_at(note.start_time, clip.loop_start) - first
            # Gated on `total` as well as on the window: Live keeps notes that
            # sit past the loop brace, and the read window can reach them.
            # Lighting one would promise a step that toggle_step refuses.
            if 0 <= index < 16 and first + index < total:
                self._grid[index] = color
                self._on[index] = True

    def _refresh_overview(self, clip):
        first = self._page * 4
        total = self._step_count()
        for row in range(4):
            for col in range(4):
                if first + col < total:
                    self._grid[row * 4 + col] = self._empty_color(first + col)
        # One read for all four lanes rather than four.
        notes = clip.get_notes_extended(self._lane_window, 4,
                                        clip.loop_start + first * STEP,
                                        4 * STEP)
        pads = self._drum_pads()
        colors = [self._lane_color(self._lane_window + lane, pads, lane)
                  for lane in range(4)]
        # Rows run bottom-up, lowest lane on the bottom row, so the pads stack
        # the same way as Live's piano roll and drum rack.
        for note in notes:
            lane = int(note.pitch) - self._lane_window
            col = step_at(note.start_time, clip.loop_start) - first
            if 0 <= lane < 4 and 0 <= col < 4 and first + col < total:
                index = (3 - lane) * 4 + col
                self._grid[index] = colors[lane]
                self._on[index] = True

    def _refresh_picker(self, clip):
        """MOD held: the 16 pitches MOD + pad can pick, drum-rack layout.

        White is the lane being edited; every other drum with a sound or with
        notes in the loop shows its drum's colour, the same as its steps. Works
        with no clip bound, so the rack's loaded pads still show.

        While the clip plays, a drum's pad flashes white on each step it plays
        (the lane's own white pad flashes its drum colour), which is the only
        place the picker says which drums are in the pattern. Which steps those are is worked out here, so _paint()
        -- which runs on every playhead step -- still reads no clip data.
        """
        base = self._lane_base
        with_notes = set()
        self._picker_hits = {}
        if clip is not None:
            total = self._step_count()
            for note in clip.get_notes_extended(base, 16, clip.loop_start,
                                                clip.loop_end - clip.loop_start):
                pitch = int(note.pitch)
                with_notes.add(pitch)
                step = step_at(note.start_time, clip.loop_start)
                if 0 <= step < total:
                    row, col = divmod(pitch - base, 4)
                    self._picker_hits.setdefault(step, set()).add(
                        (3 - row) * 4 + col)
        pads = self._drum_pads()
        # Worked out here, once per MOD press or bank move, rather than in
        # _paint_buttons(), which runs on every playhead step.
        if ARROW_LEDS:
            self._lane_arrows = (self._next_lane_bank(-1, pads) is not None,
                                 self._next_lane_bank(1, pads) is not None)
        for index in range(16):
            pitch = lane_for_pad(index, base)
            loaded = pads is not None and self._pad_loaded(pads, pitch)
            if pitch == self._lane:
                self._grid[index] = COLOR_PICK_SELECTED
            elif DRUM_COLORS and (loaded or pitch in with_notes):
                self._grid[index] = self._lane_color(pitch, pads)
            elif pitch in with_notes:
                self._grid[index] = COLOR_PICK_NOTES
            elif loaded:
                self._grid[index] = COLOR_PICK_LOADED
        self._picker_flash = {}
        for index in set().union(*self._picker_hits.values()):
            pitch = lane_for_pad(index, base)
            flash = self._lane_color(pitch, pads)
            # A pad already showing its drum colour flashes white instead, as
            # a step does when the playhead crosses a note.
            if flash == self._grid[index]:
                flash = COLOR_PLAYHEAD_ON
            self._picker_flash[index] = flash
        if LOG_MIDI:
            self._log('picker lane %d base %d grid %s'
                      % (self._lane, base, self._grid))

    def _lane_color(self, pitch, pads, row=None):
        """The colour a lane's notes light: its drum's, or the old fixed one.

        `pads` is _drum_pads(). `row` is the overview row, for LANE_COLORS
        when DRUM_COLORS is off; None is the focus view, whose notes are all
        COLOR_STEP_ON then.
        """
        if not DRUM_COLORS:
            return COLOR_STEP_ON if row is None else LANE_COLORS[row]
        name = ''
        if pads is not None and self._pad_loaded(pads, pitch):
            try:
                name = getattr(pads[pitch], 'name', '') or ''
            except Exception:
                name = ''
        return drum_color(pitch, name)

    def _pad_loaded(self, pads, pitch):
        try:
            return bool(len(pads[pitch].chains))
        except Exception:
            return False

    def _paint(self):
        """Overlay the playhead on the grid and send only what changed."""
        colors = list(self._grid)
        # No playhead over the lane picker: there it would mark a drum, not a
        # step. Instead each drum the clip plays on this step flashes.
        if self._playhead is not None and not self._mod:
            for index in self._pads_for_step(self._playhead):
                colors[index] = (COLOR_PLAYHEAD_ON if self._on[index]
                                 else COLOR_PLAYHEAD)
        elif self._playhead is not None and PICKER_FLASH:
            for index in self._picker_hits.get(self._playhead, ()):
                colors[index] = self._picker_flash[index]
        for index, color in enumerate(colors):
            if self._led[index] != color:
                self._led[index] = color
                self._send_led(index, color)
        self._paint_buttons()

    def _paint_buttons(self):
        """Show state on the buttons: play, view, the held modifier, and
        whether each arrow has anywhere to go.

        Play is lit while the bound clip plays or is queued to, since that is
        what pressing it toggles; with no launchable clip it shows the
        transport instead. The clip's playing-status listener, the song's
        is_playing listener and every button press repaint this.
        """
        if not BUTTON_LEDS:
            return
        try:
            clip = self._launchable_clip()
            if clip is not None:
                playing = bool(clip.is_playing or clip.is_triggered)
            else:
                playing = bool(self.song().is_playing)
        except Exception:
            playing = False
        left, right = self._arrow_state()
        for note, on in ((BTN_PLAY, playing),
                         (BTN_VIEW, self._view == VIEW_OVERVIEW),
                         (BTN_MOD, self._mod),
                         (BTN_LEFT if ARROW_LEDS else None, left),
                         (BTN_RIGHT if ARROW_LEDS else None, right)):
            if note is None or note < 0:
                continue
            color = BTN_LED_ON if on else BTN_LED_OFF
            if self._btn_led.get(note) != color:
                self._btn_led[note] = color
                self._send_midi((0x90 | BUTTON_CHANNEL, note, color))

    def _arrow_state(self):
        """Would '<' and '>' do anything right now? (left, right)"""
        if not ARROW_LEDS:
            return False, False
        if self._mod and self._view_held:
            return self._lane_arrows
        if self._mod:
            try:
                return (self._length_target(-1) is not None,
                        self._length_target(1) is not None)
            except Exception:
                return False, False     # the clip died; the rebind will repaint
        if self._clip is None:
            return False, False
        try:
            last = max(0, self._step_count() - 1)
        except Exception:
            return False, False         # the clip died; the rebind will repaint
        if self._view == VIEW_FOCUS:
            return self._bank > 0, self._bank < last // 16
        return self._page > 0, self._page < last // 4

    def _send_led(self, index, color):
        # Note-on, always. This device ignores a real note-off entirely and
        # silently, so velocity 0 is the only "off" it understands
        # (HARDWARE.md 3.3). The diff in _paint() is what keeps this from
        # becoming a bulk write, which the device's input buffer does not
        # survive (HARDWARE.md 3.5).
        self._send_midi((0x90 | LED_CHANNEL, LED_NOTES[index], color))

    def _all_leds_off(self):
        for index in range(16):
            self._led[index] = COLOR_STEP_OFF
            self._send_led(index, COLOR_STEP_OFF)
        if BUTTON_LEDS:
            for note in (BTN_PLAY, BTN_VIEW, BTN_MOD, BTN_LEFT, BTN_RIGHT):
                if note is not None and note >= 0:
                    self._btn_led[note] = BTN_LED_OFF
                    self._send_midi((0x90 | BUTTON_CHANNEL, note, BTN_LED_OFF))

    # ---------------------------------------------------------------- logging

    def _log(self, message):
        self.log_message(LOG_PREFIX + message)

    def _log_exception(self, where):
        # Latched, like _log_unhandled below, and for a sharper reason: _guarded
        # wraps _on_playhead, which fires per audio buffer. One persistent fault
        # there would write a full traceback ~90 times a second and bury the
        # first copy -- the only one still holding the original context.
        #
        # Keyed on the last line of the traceback (the exception type and
        # message) rather than on `where` alone, so a later, different fault in
        # the same place is still heard. Capped like _unhandled so a fault whose
        # message varies every time cannot fill Log.txt either.
        # Keyed on the deepest frame as well as the exception line, matching
        # MVave_SMC_KNOBS: `where` is coarse -- receive_midi covers pads,
        # buttons and knobs -- so a key without the frame silently discards
        # whichever subsystem failed second.
        text = traceback.format_exc()
        lines = text.strip().split('\n')
        frame = next((l.strip() for l in reversed(lines)
                      if l.strip().startswith('File "')), '')
        signature = (where, frame, lines[-1])
        if signature in self._exceptions_logged or len(self._exceptions_logged) >= 32:
            return
        self._exceptions_logged.add(signature)
        self._log('exception in %s\n%s' % (where, text))

    def _log_unhandled(self, status, data1, data2):
        # Phase 0's real payload: anything the device sends that MIDI_Map.py does
        # not describe, named exactly once. Capped so a mis-programmed preset
        # cannot fill Log.txt during a jam.
        signature = (status, data1)
        if signature in self._unhandled or len(self._unhandled) >= 48:
            return
        self._unhandled.add(signature)
        self._log('unmapped: status %02X data %d %d (channel %d)'
                  % (status, data1, data2, (status & 0x0F) + 1))


def _bars(steps):
    """16 steps -> '1 bar', 20 -> '1.25 bars'."""
    bars = steps / 16.0
    if bars == int(bars):
        bars = int(bars)
    return '%s bar%s' % (bars, '' if bars == 1 else 's')


def _clip_track(clip):
    """The track a clip is on, or None. Never raises."""
    try:
        parent = clip.canonical_parent
    except Exception:
        return None
    # A Session clip's parent is its slot, an Arrangement clip's the track.
    if hasattr(parent, 'has_clip'):
        return getattr(parent, 'canonical_parent', None)
    return parent


def _find_drum_rack(devices, depth=0):
    """The first Drum Rack in a device list, looking inside other racks'
    chains after the top level. Not inside a Drum Rack's own pads."""
    nested = []
    for device in devices:
        if getattr(device, 'can_have_drum_pads', False):
            return device
        if getattr(device, 'can_have_chains', False):
            nested.append(device)
    if depth >= 3:
        return None
    for device in nested:
        for chain in device.chains:
            found = _find_drum_rack(chain.devices, depth + 1)
            if found is not None:
                return found
    return None


def _clip_label(clip):
    """'"Beat 1" on track "Drums"', for the log. Never raises."""
    if clip is None:
        return 'no clip'
    try:
        name = '"%s"' % clip.name if clip.name else 'an unnamed clip'
    except Exception:
        return 'a deleted clip'
    try:
        return '%s on track "%s"' % (name, _clip_track(clip).name)
    except Exception:
        return name


def _span(numbers):
    if not numbers:
        return 'none'
    numbers = sorted(numbers)
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        return '%d-%d' % (numbers[0], numbers[-1])
    return ','.join(str(n) for n in numbers)
