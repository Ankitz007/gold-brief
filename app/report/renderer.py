"""Render the email: Jinja2 fills the MJML template, the MJML CLI compiles it to HTML."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape

TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "templates"
_env = Environment(
    loader=FileSystemLoader(TEMPLATE_DIR),
    autoescape=select_autoescape(["j2"], default_for_string=True, default=True),
    undefined=StrictUndefined,
)


class RenderError(RuntimeError):
    pass


def _mjml_binary() -> str:
    override = os.environ.get("MJML_BIN")
    if override:
        return override
    local = Path(__file__).resolve().parents[2] / "node_modules" / ".bin" / "mjml"
    if local.exists():
        return str(local)
    found = shutil.which("mjml")
    if not found:
        raise RenderError("mjml CLI not found; run `npm ci` or use the Docker image")
    return found


def render_html(context: dict) -> str:
    mjml_source = _env.get_template("daily.mjml.j2").render(**context)
    proc = subprocess.run(
        [_mjml_binary(), "-i", "-s", "--config.validationLevel", "strict"],
        input=mjml_source, capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RenderError(f"mjml failed: {proc.stderr.strip()[:500]}")
    return proc.stdout


def render_text(context: dict) -> str:
    lines = [
        f"THE GOLD BRIEF - {context['city_name']} - {context['report_date']} ({context['slot_label']})",
        f"Generated {context['generated_at']} (Asia/Kolkata)",
        "",
        f"24K: {context['cur24']} per gram (as of {context['as_of24']})",
        f"22K: {context['cur22']} per gram (as of {context['as_of22']})",
        *([f"NOTE: {context['stale_notice']}"] if context.get("stale_notice") else []),
        "",
        "24K price performance (INR per gram)",
    ]
    for r in context["perf"]:
        lines.append(f"  {r['label']:<9} {r['change']} ({r['pct']})")
    lines += ["", *context["notes"], "" if context["notes"] else "",
              f"Gold price data sourced from Goodreturns.in: {context['city_page_url']}",
              "Prices are indicative, source-reported rates and may not reflect the final jewellery "
              "price, which can include making charges, GST and other taxes."]
    return "\n".join(lines).strip() + "\n"
