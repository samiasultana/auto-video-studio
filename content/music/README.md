# Background Music

Drop royalty-free `.mp3`, `.wav`, or `.m4a` tracks in this folder.

- When `voiceover` is `yes`, `scripts/generate_content.py` picks a track from this folder, loops it seamlessly to match the voiceover duration, mixes it at 15% volume underneath the voice with fade-in/fade-out, and normalizes the final mix toward `-14 LUFS`.
- When `voiceover` is `no`, a track from this folder plays at normal volume (with fade-in/fade-out) for the 8-second Reel (or produces a silent audio track if this folder has no audio files yet).
