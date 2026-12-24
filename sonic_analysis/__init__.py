"""Sonic Analysis Remote. Share the authenticated Smart Fades pull server."""


async def setup(mass, manifest, config):
    from music_assistant.providers.smart_fades.remote import RemoteSonic

    return RemoteSonic(mass, manifest, config, set())
