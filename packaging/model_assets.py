"""Stage only the pinned speech assets used by the desktop launcher, on either OS."""
import hashlib
from pathlib import Path

from huggingface_hub import hf_hub_download
from huggingface_hub.errors import LocalEntryNotFoundError


def bundled_models(cache):
    shared = {
        "tokenizer.json": "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df",
        "vocabulary.txt": "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf",
    }
    models = [
        ("small.en", "d1d751a5f8271d482d14ca55d9e2deeebbae577f",
         "62b2a45b05ee59acb4a5341b33ee35e041395d378d418a18acfe4c9e768ee37a",
         "666a9605530ac1f61fa8177f3702b4dacec9966749e42610839fcc32661d5fae"),
        ("tiny.en", "0d3d19a32d3338f10357c0889762bd8d64bbdeba",
         "1a5afae06a4db91c975c9a9d78be5cc110ee4ea022ad57d55492e4550e936b2a",
         "14b1b421a90349bc551b881461426b561a874049cb9e4c4864f2ca384f6a7cc5"),
    ]
    files = []
    for name, revision, weights, config in models:
        for filename, digest in {**shared, "model.bin": weights, "config.json": config}.items():
            args = dict(repo_id=f"Systran/faster-whisper-{name}", filename=filename,
                        revision=revision, cache_dir=cache)
            try:
                asset = hf_hub_download(local_files_only=True, **args)
            except LocalEntryNotFoundError:
                asset = hf_hub_download(**args)
            with Path(asset).open("rb") as handle:
                if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                    raise ValueError(f"Incorrect checksum for {name}/{filename}")
            files.append((asset, f"models/{name}"))
    return files
