"""Which paid extras this deployment can actually run.

Stems and MIDI need optional libraries (the ``audio-ml`` and ``audio-ml-midi`` extras) that the API image may not
install; cover art and mastering need a provider key. The routes ask here before charging, so a feature this
deployment can't run is refused with 503 and costs nothing, and it switches itself on once its library or key is there.
"""

from importlib.util import find_spec

from ..settings import ApiSettings

STEMS_COMING_SOON_DETAIL = "Stem separation is coming soon. You haven't been charged."
MIDI_COMING_SOON_DETAIL = "MIDI extraction is coming soon. You haven't been charged."
DAW_EXPORT_COMING_SOON_DETAIL = "Export to DAW is coming soon. You haven't been charged."
ARTWORK_COMING_SOON_DETAIL = "Cover art generation is coming soon. You haven't been charged."
MASTERING_COMING_SOON_DETAIL = (
    "Mastering through a mastering service is coming soon. You haven't been charged. "
    "To set a song's loudness now, use Remaster on its page."
)


def _installed(*modules: str) -> bool:
    return all(find_spec(name) is not None for name in modules)


def stems_available() -> bool:
    """True when demucs and the torch audio stack it runs on are installed (see ``acemusic.stems_client``)."""
    return _installed("demucs", "torch", "torchaudio")


def midi_available() -> bool:
    """True when basic-pitch is installed (see ``acemusic.midi_client``)."""
    return _installed("basic_pitch")


def artwork_available(settings: ApiSettings) -> bool:
    return settings.artwork_enabled


def mastering_available(settings: ApiSettings, service: str) -> bool:
    """True when the service the job was asked to run on has its credentials configured."""
    configured = {
        "dolby": settings.dolby_enabled,
        "landr": settings.landr_enabled,
        "bakuage": settings.bakuage_enabled,
    }
    return configured.get(service, False)
