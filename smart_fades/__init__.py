"""Only constants at import time. MA imports these during configuration migration."""

SUPPORTED_FEATURES = set()
MIN_RAM_GB = 4.0
MIN_CPU_CORES = 2
RECOMMENDED_RAM_GB = 6.0
RECOMMENDED_CPU_CORES = 4


async def setup(mass, manifest, config):
    # Defer imports of the optional analysis APIs until the provider is enabled.
    from .remote import setup as configure

    return await configure(mass, manifest, config)
