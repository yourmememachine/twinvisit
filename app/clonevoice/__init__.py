"""Fast cloned voice: base speech recoloured into the owner's timbre.

The tone-colour converter here is adapted from OpenVoice V2
(MyShell.ai, MIT licence — see LICENSE in this folder). Only the
converter is vendored; base speech comes from a local Piper voice
per language, then this converter recolours it with the speaker
embedding extracted from the owner's own recorded sample. The
result is the owner's voice, generated on this machine in
seconds, with nothing uploaded anywhere.
"""
from __future__ import annotations

import os

import librosa
import soundfile
import torch

from . import utils
from .mel_processing import spectrogram_torch
from .models import SynthesizerTrn


class ToneColorConverter:
    def __init__(self, config_path: str, device: str = "cpu"):
        if "cuda" in device:
            assert torch.cuda.is_available()
        hps = utils.get_hparams_from_file(config_path)
        model = SynthesizerTrn(
            len(getattr(hps, "symbols", [])),
            hps.data.filter_length // 2 + 1,
            n_speakers=hps.data.n_speakers,
            **hps.model,
        ).to(device)
        model.eval()
        self.model = model
        self.hps = hps
        self.device = device
        self.version = getattr(hps, "_version_", "v1")

    def load_ckpt(self, ckpt_path: str) -> None:
        checkpoint = torch.load(
            ckpt_path, map_location=torch.device(self.device),
            weights_only=False)
        self.model.load_state_dict(checkpoint["model"], strict=False)

    def extract_se(self, ref_wav_list, se_save_path=None):
        if isinstance(ref_wav_list, str):
            ref_wav_list = [ref_wav_list]
        hps = self.hps
        gs = []
        for fname in ref_wav_list:
            audio_ref, _ = librosa.load(fname, sr=hps.data.sampling_rate)
            y = torch.FloatTensor(audio_ref).to(self.device).unsqueeze(0)
            y = spectrogram_torch(
                y, hps.data.filter_length, hps.data.sampling_rate,
                hps.data.hop_length, hps.data.win_length,
                center=False).to(self.device)
            with torch.no_grad():
                g = self.model.ref_enc(y.transpose(1, 2)).unsqueeze(-1)
                gs.append(g.detach())
        gs = torch.stack(gs).mean(0)
        if se_save_path is not None:
            os.makedirs(os.path.dirname(se_save_path), exist_ok=True)
            torch.save(gs.cpu(), se_save_path)
        return gs

    def convert(self, audio_src_path, src_se, tgt_se,
                output_path=None, tau=0.3):
        hps = self.hps
        audio, _ = librosa.load(audio_src_path, sr=hps.data.sampling_rate)
        with torch.no_grad():
            y = torch.FloatTensor(audio).to(self.device).unsqueeze(0)
            spec = spectrogram_torch(
                y, hps.data.filter_length, hps.data.sampling_rate,
                hps.data.hop_length, hps.data.win_length,
                center=False).to(self.device)
            spec_lengths = torch.LongTensor([spec.size(-1)]).to(self.device)
            audio = self.model.voice_conversion(
                spec, spec_lengths, sid_src=src_se, sid_tgt=tgt_se,
                tau=tau)[0][0, 0].data.cpu().float().numpy()
        if output_path is None:
            return audio
        soundfile.write(output_path, audio, hps.data.sampling_rate)
        return output_path
