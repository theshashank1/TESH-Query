"""
Model Manager for local GGUF models in TESH-Query.

Handles downloading models from Hugging Face, tracking installed models,
verifying system compatibility, and issuing safety warnings.
"""

import os
import requests
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
from teshq.core.hardware import detect_hardware
from teshq.utils.logging import logger

MODELS_DIR = Path.home() / ".teshq" / "models"

REGISTRY = {
    "qwen1.5b-coder": {
        "repo": "Qwen/Qwen2.5-Coder-1.5B-Instruct-GGUF",
        "file": "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf",
        "size_gb": 1.2,
        "required_ram_gb": 6,
        "description": "Ultra-lightweight, runs on low-end systems (1.5B parameter, 4-bit quant)"
    },
    "qwen3b-coder": {
        "repo": "Qwen/Qwen2.5-Coder-3B-Instruct-GGUF",
        "file": "qwen2.5-coder-3b-instruct-q4_k_m.gguf",
        "size_gb": 2.2,
        "required_ram_gb": 8,
        "description": "Recommended for most systems (3B parameter, 4-bit quant)"
    },
    "qwen7b-coder": {
        "repo": "Qwen/Qwen2.5-Coder-7B-Instruct-GGUF",
        "file": "qwen2.5-coder-7b-instruct-q4_k_m.gguf",
        "size_gb": 4.7,
        "required_ram_gb": 16,
        "description": "Higher accuracy, recommended for 16GB+ RAM (7B parameter, 4-bit quant)"
    }
}


class ModelManager:
    """Manages local GGUF files in ~/.teshq/models/"""

    def __init__(self, models_dir: Path = MODELS_DIR):
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)

    def get_installed_models(self) -> List[Dict[str, Any]]:
        """List all GGUF files in the models directory."""
        installed = []
        if not self.models_dir.exists():
            return installed

        for file in os.listdir(self.models_dir):
            if file.endswith(".gguf"):
                path = self.models_dir / file
                size_gb = path.stat().st_size / (1024 ** 3)

                # Check if it matches a registry model
                registry_name = "custom"
                desc = "User-supplied custom GGUF model"
                for name, info in REGISTRY.items():
                    if info["file"] == file:
                        registry_name = name
                        desc = info["description"]
                        break

                installed.append({
                    "name": registry_name,
                    "filename": file,
                    "path": str(path),
                    "size_gb": round(size_gb, 2),
                    "description": desc
                })
        return installed

    def check_compatibility(self, model_name: str) -> Tuple[bool, str]:
        """
        Check if the selected model is compatible with the host system resources.
        Returns (is_compatible, warning_message).
        """
        hw = detect_hardware()

        if model_name not in REGISTRY:
            # For custom models, make a general guess based on file size if known
            return True, ""

        model_info = REGISTRY[model_name]
        req_ram = model_info["required_ram_gb"]

        if hw.ram_total_gb < req_ram:
            msg = (
                f"⚠️ WARNING: This model ('{model_name}') requires at least {req_ram}GB of system RAM.\n"
                f"Your system has {hw.ram_total_gb:.1f}GB total RAM ({hw.ram_available_gb:.1f}GB available).\n"
                f"Running this model may cause severe slowdowns, out-of-memory errors, or system instability.\n"
                f"TESHQ is not liable for system crashes or data loss resulting from resource exhaustion."
            )
            return False, msg

        return True, ""

    def _validate_model_destination(self, filename: str) -> Path:
        """Validate ``filename`` as a safe path inside ``self.models_dir``."""
        if "/" in filename or "\\" in filename or os.path.isabs(filename):
            raise ValueError(f"Invalid filename: {filename}")
        dest_path = (self.models_dir / filename).resolve()
        if dest_path.parent != self.models_dir.resolve():
            raise ValueError(f"Invalid model destination: {dest_path}")
        return dest_path

    @staticmethod
    def _resolve_model_source(name_or_repo: str, filename: Optional[str]) -> Tuple[str, str]:
        """Resolve ``(repo, filename)`` from the model registry or explicit custom parameters."""
        if name_or_repo in REGISTRY:
            info = REGISTRY[name_or_repo]
            return info["repo"], info["file"]
        if not filename:
            raise ValueError("Filename must be specified for custom Hugging Face downloads.")
        return name_or_repo, filename

    @staticmethod
    def _stream_model_file(url: str, tmp_path: Path, progress_callback=None) -> None:
        """Stream a model archive from ``url`` into ``tmp_path`` with optional progress hook."""
        response = requests.get(url, stream=True, timeout=(15, 120))
        if response.status_code != 200:
            raise RuntimeError(
                f"Failed to fetch model from HF. HTTP Status: {response.status_code}. "
                "Verify the repository and filename are correct."
            )
        total_size = int(response.headers.get("content-length", 0))
        downloaded = 0
        with open(tmp_path, "wb") as fh:
            for data in response.iter_content(1024 * 1024):
                fh.write(data)
                downloaded += len(data)
                if progress_callback:
                    progress_callback(downloaded, total_size)

    def download_model(self, name_or_repo: str, filename: Optional[str] = None, progress_callback=None) -> str:
        """
        Download a GGUF model from Hugging Face.
        Returns the absolute local path to the downloaded model.
        """
        repo, file = self._resolve_model_source(name_or_repo, filename)
        dest_path = self._validate_model_destination(file)
        url = f"https://huggingface.co/{repo}/resolve/main/{file}"
        logger.info(f"Downloading from {url} to {dest_path}...")

        tmp_path = dest_path.with_name(f".{dest_path.name}.part")
        try:
            self._stream_model_file(url, tmp_path, progress_callback=progress_callback)
            os.replace(tmp_path, dest_path)
        except Exception as exc:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
            if isinstance(exc, requests.RequestException):
                raise RuntimeError(f"Network error while downloading model: {exc}") from exc
            raise
        return str(dest_path)

    def delete_model(self, filename: str) -> bool:
        """Delete a local GGUF model file."""
        target_path = self._validate_model_destination(filename)
        if target_path.exists() and target_path.suffix == ".gguf":
            target_path.unlink()
            logger.success(f"Deleted local GGUF model: {filename}")
            return True
        return False
