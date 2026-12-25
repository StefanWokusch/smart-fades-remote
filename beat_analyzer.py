"""Individual, acoustically supported Beat This peaks for lighting only."""
import asyncio


def beat_hits(beat_logits, downbeat_logits, features):
    """Keep local model peaks at 50 Hz. Never insert events at predicted intervals."""
    import numpy as np

    # Logit > 0 means probability > 0.5. Keep one maximum within +/- 60 ms.
    # Require a simultaneous rise in the same log-mel input: a model can
    # continue predicting beats during a silent break or a sustained tone.
    beats = np.asarray(beat_logits).reshape(-1)
    downs = np.asarray(downbeat_logits).reshape(-1)
    if len(beats) != len(downs) or len(beats) != len(features):
        raise ValueError("Mismatched beat frame counts")
    if features.ndim != 2 or features.shape[1] != 128:
        raise ValueError("Expected 128 Slaney mel bands")
    rise = np.empty((len(features), 3), dtype=np.float32)
    for start in range(0, len(features), 2048):
        end = min(len(features), start + 2048)
        prev = features[start - 1:start] if start else np.zeros_like(features[:1])
        delta = np.diff(features[start:end], axis=0, prepend=prev)
        np.maximum(delta, 0, out=delta)
        # 128 Slaney bands from 30 to 11000 Hz. Low ~30-210 Hz, high ~4-11 kHz.
        rise[start:end, 0] = delta.mean(axis=1)
        rise[start:end, 1] = delta[:, :7].mean(axis=1)
        rise[start:end, 2] = delta[:, 90:].mean(axis=1)
    hits, accents, levels = [], [], []
    for frame in np.flatnonzero(beats > 0):
        i = int(frame)
        start, stop = max(0, i - 3), i + 4
        if start + int(beats[start:stop].argmax()) != i:
            continue
        if hits and i - hits[-1] <= 3:
            continue
        attack = rise[start:stop].max(axis=0)
        if not attack[0] > 0.01:
            continue
        hits.append(i)
        levels.append(attack)
        if downs[start:stop].max() > 0:
            accents.append(i)
    # Relative strength per track with a floor so weak rises stay weak.
    # Share a scale for bass/treble to preserve spectral contrast.
    values = np.asarray(levels).reshape(-1, 3)
    if len(values):
        full, low, high = np.percentile(values, 95, axis=0)
        band = max(low, high, 0.05)
        values = np.rint(100 * np.clip(values / [max(full, 0.05), band, band], 0, 1))
    strength, bass, high = values.astype(int).T.tolist()
    return dict(frames=hits, downbeats=accents, strength=strength, bass=bass, high=high)


def infer(model, features, device):
    """Stitch raw predictions at the model's native 50 Hz, without meter decoding."""
    import torch
    from beat_this.inference import split_piece, aggregate_prediction

    with torch.inference_mode():
        spect = torch.from_numpy(features).to(device)
        windows, starts = split_piece(spect, 1500, border_size=6, avoid_short_end=True)
        predictions = []
        for window in windows:
            out = model(window.unsqueeze(0))
            predictions.append({key: out[key][0] for key in ("beat", "downbeat")})
        beat, down = aggregate_prediction(predictions, starts, len(spect), 1500, 6,
                                          "keep_first", device)
        return beat_hits(beat.float().cpu().numpy(), down.float().cpu().numpy(), features)


class BeatEngine:
    """One file per pull. Share only the resident weights with the stock analyzer."""

    def __init__(self, model, device):
        self.model, self.device = model, device

    async def _start_analysis(self, job, details, fmt):
        import soxr
        from music_assistant.providers.smart_fades.feature_extractor import AdvancedBeatFeatureExtractor

        self.extractor = AdvancedBeatFeatureExtractor(device=self.device)
        self.resampler = soxr.ResampleStream(fmt.sample_rate, 22050, 1, dtype="float32")
        self.chunks = []
        return True

    async def process_pcm_chunk(self, job, chunk):
        import numpy as np
        samples = np.frombuffer(chunk, dtype="<i2").astype(np.float32) / 32768
        pcm = self.resampler.resample_chunk(samples)
        if len(pcm):
            self.chunks.append(await self.extractor.process_pcm(pcm))

    async def _finalize(self, job):
        import numpy as np
        from music_assistant.models.audio_analysis import AudioAnalysisData

        tail = self.resampler.resample_chunk(np.empty(0, dtype=np.float32), last=True)
        if len(tail):
            self.chunks.append(await self.extractor.process_pcm(tail))
        self.chunks.append(await self.extractor.finalize())
        features = np.concatenate(self.chunks)
        self.chunks.clear()
        hits = await asyncio.to_thread(infer, self.model, features, self.device)
        return AudioAnalysisData(extra_data={"beat_detection_v1": hits})

    async def cancel(self, job):
        self.chunks = self.extractor = self.resampler = None
