"""Extend the pinned QEMU CoreAudio backend with a selectable input voice."""
import shutil
from pathlib import Path


def apply(src: Path) -> None:
    owned = Path(__file__).resolve().parents[2] / "runtime/qemu/audio"
    shutil.copyfile(owned / "gen5w-coreaudio-in.h", src / "audio/gen5w-coreaudio-in.h")

    def replace(path, old, new):
        target = src / path
        content = target.read_text()
        if new in content:
            return
        if content.count(old) != 1:
            raise RuntimeError(f"Unexpected QEMU CoreAudio source in {path}")
        target.write_text(content.replace(old, new))

    replace("meson.build", "modules: 'CoreAudio'", "modules: ['CoreAudio', 'AudioToolbox']")
    replace("audio/coreaudio.m", "static struct audio_pcm_ops coreaudio_pcm_ops = {",
            '#include "gen5w-coreaudio-in.h"\n\n'
            'static struct audio_pcm_ops coreaudio_pcm_ops = {\n'
            '    .init_in = coreaudio_init_in,\n'
            '    .fini_in = coreaudio_fini_in,\n'
            '    .read = coreaudio_read_in,\n'
            '    .enable_in = coreaudio_enable_in,\n'
            '    .run_buffer_in = audio_generic_run_buffer_in,')
    replace("audio/coreaudio.m",
            "    .max_voices_in  = 0,\n"
            "    .voice_size_out = sizeof (coreaudioVoiceOut),\n"
            "    .voice_size_in  = 0",
            "    .max_voices_in  = 1,\n"
            "    .voice_size_out = sizeof (coreaudioVoiceOut),\n"
            "    .voice_size_in  = sizeof(CoreaudioVoiceIn)")
    replace("qapi/audio.json",
            "    '*in':  'AudiodevCoreaudioPerDirectionOptions',\n"
            "    '*out': 'AudiodevCoreaudioPerDirectionOptions' } }",
            "    '*in':  'AudiodevCoreaudioPerDirectionOptions',\n"
            "    '*out': 'AudiodevCoreaudioPerDirectionOptions',\n"
            "    '*in-device': 'str' } }")
    replace("qapi/audio.json",
            "# @out: options of the playback stream\n#\n# Since: 4.0\n##\n"
            "{ 'struct': 'AudiodevCoreaudioOptions',",
            "# @out: options of the playback stream\n#\n"
            "# @in-device: CoreAudio input device UID (default: system input)\n#\n"
            "# Since: 4.0\n##\n{ 'struct': 'AudiodevCoreaudioOptions',")
