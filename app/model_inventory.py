"""只读枚举模型仓库；不加载权重或启动引擎。"""

import hashlib
import json
import os
import re
from pathlib import Path


def _model_name(path, root, manifests):
    if manifests:
        parts = path.relative_to(root).parts
        if len(parts) < 4 or path.stat().st_size > 1024 * 1024:
            return None
        manifest = json.loads(path.read_bytes())
        if not isinstance(manifest, dict):
            return None
        layers = manifest.get("layers")
        if not isinstance(layers, list):
            return None
        for layer in layers:
            if not isinstance(layer, dict) or layer.get("mediaType") != "application/vnd.ollama.image.model":
                continue
            digest = str(layer.get("digest", ""))
            if re.fullmatch(r"sha256:[a-f0-9]{64}", digest) and (root.parent / "blobs" / digest.replace(":", "-")).is_file():
                start = 2 if parts[:2] == ("registry.ollama.ai", "library") else int(parts[0] == "registry.ollama.ai")
                return "/".join(parts[start:-1]) + ":" + parts[-1]
        return None
    if path.suffix.lower() != ".gguf" or re.search(r"-(?!00001)\d{5}-of-\d{5}$", path.stem):
        return None
    with path.open("rb") as stream:
        if stream.read(4) == b"GGUF":
            return path.stem
    return None


def scan_model_files(extra_dirs):
    home = Path.home()
    ollama = Path(os.environ.get("OLLAMA_MODELS") or home / ".ollama" / "models")
    roots = [(ollama / "manifests", "Ollama"),
             (home / ".lmstudio" / "models", "LM Studio"),
             (home / ".cache" / "lm-studio" / "models", "LM Studio")]
    roots.extend((path, "GGUF") for path in extra_dirs)
    items, sources = {}, []
    for root, engine in dict.fromkeys(roots):
        source = {"engine": engine, "location": str(root), "status": "ok", "count": 0}
        sources.append(source)
        def on_error(exc):
            source["status"] = "missing" if isinstance(exc, FileNotFoundError) and Path(exc.filename) == root else "partial"
        inspected = 0
        for directory, children, names in os.walk(root, onerror=on_error):
            folder = Path(directory)
            children[:] = sorted(n for n in children if not (folder / n).is_symlink()
                                 and not os.path.isjunction(folder / n))
            inspected += 1 + len(names)
            if inspected > 20000:
                source["status"] = "partial"
                break
            for filename in sorted(names):
                path = folder / filename
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    name = _model_name(path, root, engine == "Ollama")
                except (OSError, ValueError):
                    source["status"] = "partial"
                    continue
                if name:
                    source["count"] += 1
                    items.setdefault(path, {
                        "id": "file_" + hashlib.sha256(os.fsencode(path)).hexdigest(),
                        "engine": engine, "model_name": name, "display_name": name,
                        "status": "downloaded", "path": str(path),
                        "next_step": "启动 Ollama 并重新扫描" if engine == "Ollama" else "在本机引擎中加载该文件，启动接口后重新扫描",
                    })
    return list(items.values()), sources
