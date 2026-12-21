"""
CLI Commands for managing the local GGUF LLM backend in TESH-Query.

Provides commands to inspect hardware acceleration, local model status,
and run smoke tests against local GGUF weights.
"""

import json
import os
from typing import Any

import typer
from rich.markup import escape as _rich_escape
from rich.panel import Panel

from teshq.cli.ui import error, handle_error, print_header, status, tip
from teshq.cli.ui.theme import ROUNDED_BOX, Colors, Icons, console
from teshq.config.loader import get_settings
from teshq.core.hardware import detect_hardware
from teshq.core.inference import InferenceConfig, InferenceRuntime, is_llama_cpp_installed
from teshq.core.model_manager import ModelManager

app = typer.Typer(
    name="local",
    help="Manage local GGUF models, hardware acceleration, and offline inference.",
    invoke_without_command=True,
)

PANEL_OUTPUT = "📊 Output Options"
PANEL_INFERENCE = "⚡ Inference Parameters"


@app.callback(invoke_without_command=True)
def local_default(ctx: typer.Context):
    """Default handler: Display local backend status and hardware profile."""
    if ctx.invoked_subcommand is None:
        local_status(as_json=False)


def _is_llama_cpp_installed() -> bool:
    """Return True when the optional llama-cpp-python runtime can be imported."""
    return is_llama_cpp_installed()


def _list_installed_local_models() -> list:
    """Safely enumerate local GGUF models without failing status inspection on I/O errors."""
    try:
        return ModelManager().get_installed_models()
    except OSError:
        return []


def _build_local_backend_badges(
    llama_installed: bool,
    model_path: str,
    model_exists: bool,
    model_size_gb: float,
    installed_models: list,
) -> tuple:
    """Format Rich markup badges for llama-cpp engine and configured local GGUF model."""
    backend_badge = (
        f"[bold {Colors.SUCCESS}]{Icons.check()} Installed & Available[/bold {Colors.SUCCESS}]"
        if llama_installed
        else f"[bold {Colors.WARNING}]{Icons.warn()} Not Installed (run: pip install teshq\\[local])[/bold {Colors.WARNING}]"
    )
    if model_exists:
        model_badge = (
            f"[bold {Colors.SUCCESS}]{Icons.check()} {_rich_escape(os.path.basename(model_path))}[/bold {Colors.SUCCESS}] "
            f"[dim]({model_size_gb:.2f} GB)[/dim]"
        )
    elif model_path:
        model_badge = f"[bold {Colors.ERROR}]{Icons.cross()} File Missing: {_rich_escape(model_path)}[/bold {Colors.ERROR}]"
    elif installed_models:
        first_m = installed_models[0]
        model_badge = (
            f"[bold {Colors.WARNING}]Unconfigured[/bold {Colors.WARNING}] "
            f"[dim](Found downloaded: {_rich_escape(first_m['filename'])})[/dim]"
        )
    else:
        model_badge = f"[{Colors.TEXT_MUTED}]No local model installed or configured[/{Colors.TEXT_MUTED}]"
    return backend_badge, model_badge


def _render_local_status_hud(
    llama_installed: bool,
    model_exists: bool,
    installed_models: list,
    hw: Any,
    backend_badge: str,
    model_badge: str,
) -> None:
    """Render the rich Local Inference Engine HUD panel and next-step tips."""
    print_header("Local LLM Backend Status", level=2)
    gpu_desc = (
        f"{hw.gpu_name} ({hw.gpu_vram_mb} MB VRAM, {hw.gpu_backend.upper()})"
        if hw.gpu_name
        else "CPU Only (No dedicated GPU detected)"
    )
    ram_line = (
        f"  • Memory:          [bold {Colors.TEXT_PRIMARY}]{hw.ram_total_gb:.1f} GB Total[/bold {Colors.TEXT_PRIMARY}] "
        f"[dim]({hw.ram_available_gb:.1f} GB available)[/dim]"
    )
    status_text = (
        f"[{Colors.TEXT_TERTIARY}]Engine (llama-cpp):[/{Colors.TEXT_TERTIARY}] {backend_badge}\n"
        f"[{Colors.TEXT_TERTIARY}]Active Local Model:[/{Colors.TEXT_TERTIARY}] {model_badge}\n\n"
        f"[{Colors.TEXT_TERTIARY}]Host Hardware:[/{Colors.TEXT_TERTIARY}]\n"
        f"  • CPU:             [bold {Colors.TEXT_PRIMARY}]{hw.cpu_cores} Cores[/bold {Colors.TEXT_PRIMARY}]\n"
        f"{ram_line}\n"
        f"  • Acceleration:    [bold {Colors.AI_ACCENT}]{gpu_desc}[/bold {Colors.AI_ACCENT}]\n\n"
        f"[{Colors.TEXT_TERTIARY}]Hardware Recommendations:[/{Colors.TEXT_TERTIARY}]\n"
        f"  • Recommended Model: [bold {Colors.PRIMARY}]Sub-4B parameters (e.g. Qwen 1.5B/3B)[/bold {Colors.PRIMARY}]\n"
        f"  • Quantization:      [bold {Colors.TEXT_SECONDARY}]{hw.recommended_quant}[/bold {Colors.TEXT_SECONDARY}]\n"
        f"  • Context Budget:    [bold {Colors.TEXT_SECONDARY}]"
        f"{hw.recommended_n_ctx} tokens[/bold {Colors.TEXT_SECONDARY}]\n"
        f"  • GPU Layer Offload: [bold {Colors.TEXT_SECONDARY}]"
        f"{hw.recommended_n_gpu_layers} layers[/bold {Colors.TEXT_SECONDARY}]"
    )
    console.print(
        Panel(
            status_text,
            title=f"[bold {Colors.PRIMARY}]{Icons.brain()} Local Inference Engine HUD[/bold {Colors.PRIMARY}]",
            box=ROUNDED_BOX,
            border_style=Colors.BORDER_DEFAULT,
            expand=False,
        )
    )
    if not llama_installed:
        tip("To enable local GGUF models on this system:")
        console.print(f"  [bold {Colors.PRIMARY}]pip install teshq\\[local][/bold {Colors.PRIMARY}]\n")
    elif not model_exists and installed_models:
        first_m = installed_models[0]
        tip(f"To configure your downloaded {first_m['filename']} model:")
        cfg_cmd = f'teshq config --llm-provider local --local-model-path "{first_m["path"]}"'
        console.print(f"  [bold {Colors.PRIMARY}]{cfg_cmd}[/bold {Colors.PRIMARY}]\n")


@app.command(name="status")
def local_status(
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Output hardware detection and local backend status in JSON format.",
        rich_help_panel=PANEL_OUTPUT,
    ),
):
    """
    Check the status of the local backend, including hardware support and installed models.
    """
    try:
        llama_installed = _is_llama_cpp_installed()
        hw = detect_hardware()
        model_path = get_settings().local_model_path or ""
        model_exists = os.path.isfile(model_path) if model_path else False
        model_size_gb = (os.path.getsize(model_path) / (1024 ** 3)) if model_exists else 0.0
        installed_models = _list_installed_local_models()

        if as_json:
            result = {
                "llama_installed": llama_installed,
                "hardware": {
                    "cpu_cores": hw.cpu_cores,
                    "ram_total_gb": hw.ram_total_gb,
                    "ram_available_gb": hw.ram_available_gb,
                    "gpu_name": hw.gpu_name,
                    "gpu_vram_mb": hw.gpu_vram_mb,
                    "gpu_backend": hw.gpu_backend,
                    "recommended_quant": hw.recommended_quant,
                    "recommended_gpu_layers": hw.recommended_n_gpu_layers,
                    "recommended_ctx": hw.recommended_n_ctx,
                },
                "configured_model": {
                    "path": model_path,
                    "exists": model_exists,
                    "size_gb": round(model_size_gb, 2),
                },
                "installed_models_count": len(installed_models),
            }
            print(json.dumps(result, indent=2))
            raise typer.Exit(0)

        backend_badge, model_badge = _build_local_backend_badges(
            llama_installed, model_path, model_exists, model_size_gb, installed_models
        )
        _render_local_status_hud(llama_installed, model_exists, installed_models, hw, backend_badge, model_badge)
    except typer.Exit:
        raise
    except KeyboardInterrupt:
        console.print(f"\n[{Colors.TEXT_MUTED}]Operation cancelled.[/{Colors.TEXT_MUTED}]")
        raise typer.Exit(0)
    except Exception as exc:
        if as_json:
            print(json.dumps({"error": str(exc)}, indent=2))
            raise typer.Exit(1)
        handle_error(exc, "Local Backend Status", suggest_action="Check hardware dependencies with 'teshq health'")
        raise typer.Exit(1)


@app.command(name="test")
def local_test(
    prompt: str = typer.Option(
        "Select 1 as test_val;",
        "--prompt",
        "-p",
        help="Prompt to run against the model.",
        rich_help_panel=PANEL_INFERENCE,
    ),
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="Display verbose token generation metrics.",
        rich_help_panel=PANEL_INFERENCE,
    ),
):
    """
    Perform a smoke test of the local GGUF runtime to verify speed and hardware acceleration.
    """
    print_header("Local Backend Smoke Test", level=2)

    if not _is_llama_cpp_installed():
        error("llama-cpp-python is not installed. Run: pip install teshq\\[local]")
        raise typer.Exit(1)

    s = get_settings()
    model_path = s.local_model_path or ""

    runtime = InferenceRuntime()
    config = InferenceConfig(
        model_path=model_path,
        n_ctx=s.local_n_ctx,
        n_gpu_layers=s.local_n_gpu_layers,
        n_threads=s.local_n_threads,
        verbose=verbose,
    )

    try:
        with status("Loading model in-process...", success_message="Model loaded successfully."):
            runtime.load(config)

        with status("Running generation for test prompt...", success_message="Generation finished."):
            result = runtime.generate(
                prompt=prompt,
                max_tokens=64,
                temperature=0.0,
            )

        console.print(f"\n[bold {Colors.TEXT_PRIMARY}]Prompt:[/bold {Colors.TEXT_PRIMARY}] {_rich_escape(prompt)}")
        console.print(
            f"[bold {Colors.SUCCESS}]Generated Output:[/bold {Colors.SUCCESS}] {_rich_escape(result.text)}\n"
        )

        latency_str = f"{result.latency_ms:.2f} ms"
        tok_per_sec = (result.completion_tokens / result.latency_ms) * 1000 if result.latency_ms > 0 else 0.0

        metrics_text = (
            f"Latency: {latency_str} | Generated: {result.completion_tokens} tokens | "
            f"Speed: {tok_per_sec:.2f} tok/s"
        )
        tip(metrics_text)

    except typer.Exit:
        raise
    except KeyboardInterrupt:
        console.print(f"\n[{Colors.TEXT_MUTED}]Smoke test cancelled.[/{Colors.TEXT_MUTED}]")
        raise typer.Exit(0)
    except Exception as e:
        error(f"Test failed with error: {e}")
        raise typer.Exit(1)
    finally:
        runtime.unload()


if __name__ == "__main__":
    app()
