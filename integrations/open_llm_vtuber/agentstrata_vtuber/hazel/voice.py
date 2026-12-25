"""The optional v5 engine runs in its own GPU environment, never inside the Gateway."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import wave


def emotion(text: str) -> str:
    if re.search("晚安|辛苦|休息|别急|没关系|慢慢|早些睡", text):
        return "gentle"
    if re.search("注意安全|小心|快停|危险", text):
        return "fierce"
    if re.search("哈哈|太好了|好耶|真棒|！|!", text):
        return "happy"
    if re.search(r"[？?]|哪(?:一?[种个]|里|儿)|为什么|怎么|什么|[吗呢][。.]*$", text):
        return "curious"
    return "neutral"


def segments(text: str):
    while len(text) > 180:
        cut = max(text.rfind(c, 0, 180) + 1 for c in "，。！？；,.!?;\n")
        if cut < 48:
            cut = 180
        yield text[:cut]
        text = text[cut:].strip()
    if text:
        yield text


def synthesize(text, generate) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
        for piece in segments(text):
            with wave.open(io.BytesIO(generate(piece)), "rb") as source:
                if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 48000):
                    raise ValueError("Expected mono 48 kHz PCM16")
                frames = source.getnframes()
                data = source.readframes(frames)
                if not frames or len(data) != frames * 2:
                    raise ValueError("Empty or truncated speech")
                wav.writeframes(data)
    return buf.getvalue()


def checked(path: Path, digest: str) -> Path:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024**2), b""):
            sha.update(block)
    if sha.hexdigest() != digest:
        raise ValueError(f"Unexpected speech asset: {path.name}")
    return path


def load_engine(assets: Path):
    v5 = assets / "v5"
    ref = assets / "reference"
    upstream = v5 / "upstream"
    code = v5 / "reference-code"
    gpt = checked(
        v5 / "weights/hazel_v5_expressive_gpt-e6.ckpt",
        "092d64500b6b687d1d65fcbd575d6a77bed02199592d621f22d082a5c72f83eb",
    )
    vits = checked(
        v5 / "weights/hazel_v5dev_lastmonth_clean2_e2_s1156.pth",
        "7cc3053213d571e0dd4d646b01f1a37397ae7ecc752be01f42cdc96f45d99b81",
    )
    checked(code / "opt_v5_engine.py", "b7c73f937cb4257c7909875e4aed9d4bce93e618022b5b160cec7c0b98126fd4")
    checked(code / "studio_clean.py", "d369e0f33ad2e9443298691153aa130d70ca74bef2f4b867e175ddfddbda93dd")
    checked(code / "audio_compat.py", "523149f9b5ddb3d60710ee0bc1d872f7900164f73caef4159b4e8d3a729eaf04")
    os.environ.update(
        HZM_GSV_ROOT=str(upstream),
        NLTK_DATA=str(upstream / "nltk_data"),
        TRANSFORMERS_OFFLINE="1",
        HF_HUB_OFFLINE="1",
        TOKENIZERS_PARALLELISM="false",
        TORCH_FORCE_WEIGHTS_ONLY_LOAD="1",
        MPLCONFIGDIR=str(assets / "mpl"),
        PATH=str(upstream / "runtime") + os.pathsep + os.environ["PATH"],
    )
    sys.path[:0] = [str(code), str(upstream), str(upstream / "GPT_SoVITS")]
    os.chdir(upstream)
    import numpy as np
    import soundfile as sf
    import torch
    from utils import HParams
    from opt_v5_engine import load_opt_v5
    from studio_clean import apply_studio_natural

    torch.serialization.add_safe_globals([HParams])
    torch.set_num_threads(4)
    info = json.loads((ref / "emotion_refs.json").read_text(encoding="utf8"))["presets"]
    engine = load_opt_v5(
        variant="v5dev",
        gpt_weights=gpt,
        vits_weights=vits,
        force_version="v5dev",
        enable_opt=True,
        batch_cfg=True,
        sample_steps=8,
        cfg_rate=1.30,
        cfg_stop_t=0.85,
        noise_temp=0.8,
        ode_solver="midpoint",
        text_split_method="cut_sent",
    )

    def generate(text):
        mode = emotion(text)
        preset = info[mode]
        with (
            open(os.devnull, "w") as sink,
            contextlib.redirect_stdout(sink),
            contextlib.redirect_stderr(sink),
        ):
            data, _ = engine(
                text,
                reference=(ref / (mode + ".wav"), preset["text"]),
                override_fragment_interval=preset["fragment_interval"],
                override_cfg=preset["cfg_rate"],
                override_speed=preset["speed_mult"],
                override_sampling={k: preset[k] for k in ("top_k", "top_p", "temperature")},
            )
        pcm, rate = sf.read(io.BytesIO(data), dtype="float32")
        clean = apply_studio_natural(pcm, rate)
        if not np.isfinite(clean).all() or np.max(np.abs(clean)) < 0.005:
            raise ValueError("No audible speech")
        output = io.BytesIO()
        sf.write(output, np.clip(clean, -0.98, 0.98), rate, subtype="PCM_16", format="WAV")
        return output.getvalue()

    return generate


def main():
    import uvicorn
    from ..voice_service import create_voice_app

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    auth = os.environ.pop("AGENTSTRATA_HAZEL_VOICE_AUTH")
    assets = args.assets.resolve(strict=True)
    voice_id = hashlib.sha256((assets / "reference/neutral.wav").read_bytes()).hexdigest()
    generate = load_engine(assets)
    app = create_voice_app(
        lambda text: synthesize(text, generate),
        auth=auth,
        voice_id=voice_id,
        port=args.port,
        engine="gpt-sovits-v5dev",
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
