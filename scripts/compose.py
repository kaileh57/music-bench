#!/usr/bin/env python3
"""
Melody Composer - Multi-Voice MIDI Generation with High-Quality Synthesis

Generates MIDI files from melodic specifications and synthesizes to WAV using
FluidSynth (with GM soundfont) or a sophisticated software fallback.

Usage: python compose.py <output_path> [--wav]

Input via stdin as JSON:
{
    "title": "My Composition",
    "tempo": 90,
    "time_signature": [4, 4],
    "voices": [
        {
            "name": "Melody",
            "instrument": 0,
            "channel": 0,
            "notes": [
                {"pitch": 60, "duration": 1.0, "velocity": 80, "start": 0.0},
                ...
            ]
        },
        {
            "name": "Bass",
            "instrument": 32,
            "channel": 1,
            "notes": [...]
        }
    ]
}

Legacy single-voice format (with "notes" at root) is still supported.

Instrument numbers follow General MIDI:
  0-7: Piano family (0=Acoustic Grand, 4=Electric Piano)
  24-31: Guitar family (25=Steel Guitar, 26=Jazz Guitar)
  32-39: Bass family (32=Acoustic Bass, 33=Electric Bass)
  40-47: Strings (40=Violin, 42=Cello, 48=String Ensemble)
  56-63: Brass (56=Trumpet, 57=Trombone)
  64-71: Reed (65=Alto Sax, 66=Tenor Sax)
  72-79: Pipe (73=Flute, 71=Clarinet)
  80-87: Synth Lead (80=Square, 81=Sawtooth)
  88-95: Synth Pad (88=New Age, 89=Warm Pad)
"""

import sys
import json
import math
import struct
import subprocess
import tempfile
import os
import numpy as np
from pathlib import Path

SOUNDFONT_PATH = "/usr/share/sounds/sf2/FluidR3_GM.sf2"


def create_midi(voices, tempo, time_sig, title):
    """Generate a multi-track MIDI file as bytes."""
    
    ticks_per_beat = 480
    
    def var_len(value):
        result = []
        result.append(value & 0x7F)
        value >>= 7
        while value:
            result.append((value & 0x7F) | 0x80)
            value >>= 7
        return bytes(reversed(result))
    
    tracks = []
    
    # Track 0: Tempo and time signature
    track0_events = []
    title_bytes = title.encode('ascii', errors='replace')[:127]
    track0_events.append((0, bytes([0xFF, 0x03, len(title_bytes)]) + title_bytes))
    
    us_per_beat = int(60_000_000 / tempo)
    track0_events.append((0, bytes([0xFF, 0x51, 0x03,
                                    (us_per_beat >> 16) & 0xFF,
                                    (us_per_beat >> 8) & 0xFF,
                                    us_per_beat & 0xFF])))
    
    track0_events.append((0, bytes([0xFF, 0x58, 0x04,
                                    time_sig[0],
                                    int(math.log2(time_sig[1])),
                                    24, 8])))
    
    track0_events.append((0, bytes([0xFF, 0x2F, 0x00])))
    tracks.append(track0_events)
    
    # One track per voice
    for voice in voices:
        track_events = []
        channel = voice.get('channel', 0) & 0x0F
        instrument = voice.get('instrument', 0) & 0x7F
        voice_name = voice.get('name', 'Voice')
        notes = voice.get('notes', [])
        
        # Track name
        name_bytes = voice_name.encode('ascii', errors='replace')[:127]
        track_events.append((0, bytes([0xFF, 0x03, len(name_bytes)]) + name_bytes))
        
        # Program change
        track_events.append((0, bytes([0xC0 | channel, instrument])))
        
        # Note events
        note_events = []
        for note in notes:
            pitch = max(0, min(127, int(note['pitch'])))
            velocity = max(1, min(127, int(note.get('velocity', 80))))
            start_tick = int(note['start'] * ticks_per_beat)
            duration_ticks = max(1, int(note['duration'] * ticks_per_beat))
            
            note_events.append((start_tick, 'on', pitch, velocity, channel))
            note_events.append((start_tick + duration_ticks, 'off', pitch, 0, channel))
        
        note_events.sort(key=lambda x: (x[0], x[1] == 'on'))
        
        current_tick = 0
        for tick, event_type, pitch, vel, ch in note_events:
            delta = tick - current_tick
            current_tick = tick
            if event_type == 'on':
                track_events.append((delta, bytes([0x90 | ch, pitch, vel])))
            else:
                track_events.append((delta, bytes([0x80 | ch, pitch, vel])))
        
        track_events.append((0, bytes([0xFF, 0x2F, 0x00])))
        tracks.append(track_events)
    
    # Build MIDI file
    num_tracks = len(tracks)
    header = b'MThd' + struct.pack('>I', 6) + struct.pack('>HHH', 1, num_tracks, ticks_per_beat)
    
    midi_data = header
    for track_events in tracks:
        track_data = b''
        for delta, data in track_events:
            track_data += var_len(delta) + data
        midi_data += b'MTrk' + struct.pack('>I', len(track_data)) + track_data
    
    return midi_data


def synthesize_with_fluidsynth(midi_path, wav_path, sample_rate=44100):
    """Use FluidSynth for high-quality synthesis."""
    if not os.path.exists(SOUNDFONT_PATH):
        return False
    
    try:
        result = subprocess.run([
            'fluidsynth',
            '-ni',
            '-g', '0.6',
            '-R', '1',
            '-C', '1', 
            '-r', str(sample_rate),
            '-F', wav_path,
            SOUNDFONT_PATH,
            midi_path
        ], capture_output=True, timeout=120)
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def synthesize_software(voices, tempo, sample_rate=44100):
    """Sophisticated software synthesis fallback with multiple timbres."""
    
    if not voices:
        return b''
    
    # Find total duration
    max_end = 0
    for voice in voices:
        for n in voice.get('notes', []):
            max_end = max(max_end, n['start'] + n['duration'])
    
    seconds_per_beat = 60.0 / tempo
    total_seconds = max_end * seconds_per_beat + 2.0
    total_samples = int(total_seconds * sample_rate)
    
    audio = np.zeros(total_samples, dtype=np.float64)
    
    def midi_to_freq(midi_note):
        return 440.0 * (2 ** ((midi_note - 69) / 12.0))
    
    def envelope(t, attack, decay, sustain, release, duration):
        t = np.asarray(t)
        env = np.zeros_like(t)
        
        attack_mask = t < attack
        env[attack_mask] = t[attack_mask] / attack if attack > 0 else 1.0
        
        decay_mask = (t >= attack) & (t < attack + decay)
        if decay > 0:
            env[decay_mask] = 1.0 - (1.0 - sustain) * (t[decay_mask] - attack) / decay
        
        sustain_mask = (t >= attack + decay) & (t < duration)
        env[sustain_mask] = sustain
        
        release_mask = (t >= duration) & (t < duration + release)
        if release > 0:
            env[release_mask] = sustain * (1.0 - (t[release_mask] - duration) / release)
        
        return np.clip(env, 0, 1)
    
    def get_timbre(instrument):
        """Return synthesis parameters based on GM instrument family."""
        family = instrument // 8
        
        if family == 0:  # Piano
            return {'harmonics': [1.0, 0.4, 0.2, 0.1, 0.05], 'attack': 0.005, 'decay': 0.3, 'sustain': 0.4, 'release': 0.5}
        elif family == 3:  # Organ
            return {'harmonics': [1.0, 0.0, 0.5, 0.0, 0.25, 0.0, 0.125], 'attack': 0.01, 'decay': 0.05, 'sustain': 0.9, 'release': 0.1}
        elif family == 4:  # Guitar
            return {'harmonics': [1.0, 0.5, 0.3, 0.2, 0.1], 'attack': 0.002, 'decay': 0.2, 'sustain': 0.3, 'release': 0.3}
        elif family in [5, 6]:  # Bass
            return {'harmonics': [1.0, 0.7, 0.3, 0.1], 'attack': 0.01, 'decay': 0.15, 'sustain': 0.6, 'release': 0.2}
        elif family in [7, 8]:  # Strings
            return {'harmonics': [1.0, 0.6, 0.4, 0.25, 0.15, 0.1], 'attack': 0.08, 'decay': 0.1, 'sustain': 0.8, 'release': 0.4}
        elif family in [9, 10]:  # Brass/Reed
            return {'harmonics': [1.0, 0.8, 0.6, 0.5, 0.3, 0.2], 'attack': 0.03, 'decay': 0.1, 'sustain': 0.75, 'release': 0.15}
        elif family == 11:  # Flute/Pipe
            return {'harmonics': [1.0, 0.1, 0.05], 'attack': 0.04, 'decay': 0.05, 'sustain': 0.85, 'release': 0.15}
        elif family in [12, 13]:  # Synth lead
            return {'harmonics': [1.0, 0.5, 0.25, 0.125], 'attack': 0.01, 'decay': 0.1, 'sustain': 0.7, 'release': 0.2, 'type': 'saw'}
        elif family in [14, 15]:  # Synth pad
            return {'harmonics': [1.0, 0.3, 0.2, 0.1], 'attack': 0.3, 'decay': 0.2, 'sustain': 0.7, 'release': 0.8}
        else:
            return {'harmonics': [1.0, 0.5, 0.25, 0.125], 'attack': 0.02, 'decay': 0.1, 'sustain': 0.7, 'release': 0.3}
    
    # Render each voice
    for voice in voices:
        instrument = voice.get('instrument', 0)
        timbre = get_timbre(instrument)
        
        for note in voice.get('notes', []):
            freq = midi_to_freq(note['pitch'])
            velocity = note.get('velocity', 80) / 127.0
            start_sec = note['start'] * seconds_per_beat
            duration_sec = note['duration'] * seconds_per_beat
            
            start_sample = int(start_sec * sample_rate)
            render_duration = duration_sec + timbre['release'] + 0.1
            end_sample = min(int((start_sec + render_duration) * sample_rate), total_samples)
            num_samples = end_sample - start_sample
            
            if num_samples <= 0:
                continue
            
            t = np.arange(num_samples) / sample_rate
            env = envelope(t, timbre['attack'], timbre['decay'], timbre['sustain'], timbre['release'], duration_sec)
            
            # Additive synthesis
            sample = np.zeros(num_samples)
            for i, amp in enumerate(timbre['harmonics']):
                harmonic_freq = freq * (i + 1)
                if harmonic_freq < sample_rate / 2:
                    sample += amp * np.sin(2 * np.pi * harmonic_freq * t)
            
            # Slight detuning for richness
            sample += 0.02 * np.sin(2 * np.pi * freq * 1.003 * t)
            sample += 0.02 * np.sin(2 * np.pi * freq * 0.997 * t)
            
            audio[start_sample:end_sample] += sample * env * velocity * 0.12
    
    # Simple reverb (Schroeder-style comb filters)
    reverb_audio = np.copy(audio)
    delays_ms = [29, 37, 43, 53]
    decay = 0.4
    for delay_ms in delays_ms:
        delay_samples = int(delay_ms * sample_rate / 1000)
        if delay_samples < len(reverb_audio):
            delayed = np.zeros_like(reverb_audio)
            delayed[delay_samples:] = reverb_audio[:-delay_samples] * decay
            reverb_audio += delayed * 0.15
    
    audio = 0.85 * audio + 0.15 * reverb_audio
    
    # Soft clipping and normalization
    audio = np.tanh(audio * 1.5) / 1.5
    max_val = np.max(np.abs(audio)) or 1.0
    audio = (audio / max_val * 0.9 * 32767).astype(np.int16)
    
    # Create WAV
    wav_buffer = bytearray()
    wav_buffer.extend(b'RIFF')
    wav_buffer.extend(struct.pack('<I', 36 + len(audio) * 2))
    wav_buffer.extend(b'WAVE')
    wav_buffer.extend(b'fmt ')
    wav_buffer.extend(struct.pack('<I', 16))
    wav_buffer.extend(struct.pack('<H', 1))
    wav_buffer.extend(struct.pack('<H', 1))
    wav_buffer.extend(struct.pack('<I', sample_rate))
    wav_buffer.extend(struct.pack('<I', sample_rate * 2))
    wav_buffer.extend(struct.pack('<H', 2))
    wav_buffer.extend(struct.pack('<H', 16))
    wav_buffer.extend(b'data')
    wav_buffer.extend(struct.pack('<I', len(audio) * 2))
    wav_buffer.extend(audio.tobytes())
    
    return bytes(wav_buffer)


def normalize_input(data):
    """Convert legacy single-voice format to multi-voice format."""
    if 'voices' in data:
        return data['voices']
    elif 'notes' in data:
        return [{
            'name': 'Melody',
            'instrument': data.get('instrument', 0),
            'channel': 0,
            'notes': data['notes']
        }]
    else:
        return []


def main():
    if len(sys.argv) < 2:
        print("Usage: python compose.py <output_path> [--wav]", file=sys.stderr)
        print("Provide composition JSON via stdin", file=sys.stderr)
        sys.exit(1)
    
    output_path = sys.argv[1]
    generate_wav = '--wav' in sys.argv
    
    try:
        data = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        print(f"Error parsing JSON: {e}", file=sys.stderr)
        sys.exit(1)
    
    title = data.get('title', 'Untitled')
    tempo = data.get('tempo', 90)
    time_sig = data.get('time_signature', [4, 4])
    voices = normalize_input(data)
    
    if not voices or not any(v.get('notes') for v in voices):
        print("Error: No notes provided", file=sys.stderr)
        sys.exit(1)
    
    # Generate MIDI
    midi_data = create_midi(voices, tempo, time_sig, title)
    midi_path = output_path if output_path.endswith('.mid') else output_path + '.mid'
    
    with open(midi_path, 'wb') as f:
        f.write(midi_data)
    print(f"Created: {midi_path}")
    
    # Generate WAV
    if generate_wav:
        wav_path = midi_path.rsplit('.', 1)[0] + '.wav'
        
        # Try FluidSynth first
        if synthesize_with_fluidsynth(midi_path, wav_path):
            print(f"Created: {wav_path} (FluidSynth)")
        else:
            # Fallback to software synthesis
            wav_data = synthesize_software(voices, tempo)
            with open(wav_path, 'wb') as f:
                f.write(wav_data)
            print(f"Created: {wav_path} (software synth)")


if __name__ == '__main__':
    main()
