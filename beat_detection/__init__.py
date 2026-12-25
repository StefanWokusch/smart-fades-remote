"""Independent per-hit analysis over the existing authenticated worker pool."""


async def setup(mass, manifest, config):
    from music_assistant.providers.smart_fades.remote import RemoteBeats

    return RemoteBeats(mass, manifest, config, set())
