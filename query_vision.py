#!/usr/bin/env python3
"""
Send a WCS field notes PDF to one or more vision models with a prompt from a file.
Results are written to a directory named after the PDF file.

Usage:
    python query_vision.py <pdf_file> <prompt_file> [--models MODEL1,MODEL2,...] [--dpi DPI] [--outdir DIR]

Examples:
    python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" prompt.txt
    python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" prompt.txt --models gpt-4.1,gpt-4o-mini
    python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" prompt.txt --dpi 300
"""

import argparse
import asyncio
import base64
import io
import json
import os
import re
import sys
from openai import AsyncOpenAI, RateLimitError
from pdf2image import convert_from_path
from form_models import build_document_model, load_classifications


DEFAULT_MODELS = [
    "DeepSeek-V3.2",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4o-mini",
    "gpt-5",
    "o1-mini",
]


def pdf_pages_as_base64(pdf_path: str, dpi: int = 200) -> list[str]:
    """Convert each PDF page to a JPEG and return as list of base64 strings."""
    pages = convert_from_path(pdf_path, dpi=dpi, fmt="jpeg")
    result = []
    for page in pages:
        buf = io.BytesIO()
        page.save(buf, format="JPEG")
        result.append(base64.b64encode(buf.getvalue()).decode("utf-8"))
    return result


def load_prompt(prompt_path: str) -> str:
    with open(prompt_path, "r") as f:
        return f.read().strip()


def safe_filename(model: str) -> str:
    """Convert a model name to a safe filename."""
    return model.replace("/", "-").replace(":", "-")


async def query_model(
    client: AsyncOpenAI,
    model: str,
    pages_b64: list[str],
    prompt_text: str,
    out_path: str,
    page_types: dict[str, str] | None = None,
) -> None:
    content = [
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{b64}", "detail": "high"},
        }
        for b64 in pages_b64
    ]
    content.append({"type": "text", "text": prompt_text})
    messages = [{"role": "user", "content": content}]

    # Build a structured response model if we have page classifications
    document_model = build_document_model(page_types) if page_types else None

    print(f"  [{model}] querying{'  (structured)' if document_model else ''}...", file=sys.stderr)
    max_retries = 5
    for attempt in range(max_retries):
        try:
            if document_model:
                response = await client.beta.chat.completions.parse(
                    model=model,
                    messages=messages,
                    response_format=document_model,
                )
                parsed = response.choices[0].message.parsed
                result = parsed.model_dump_json(indent=2)
            else:
                response = await client.chat.completions.create(
                    model=model,
                    messages=messages,
                )
                result = response.choices[0].message.content
            with open(out_path, "w") as f:
                f.write(result)
            print(f"  [{model}] done -> {out_path}", file=sys.stderr)
            return
        except RateLimitError as e:
            match = re.search(r'retry after (\d+) second', str(e), re.IGNORECASE)
            wait = int(match.group(1)) if match else 60 * (2 ** attempt)
            print(f"  [{model}] rate limited, retrying in {wait}s (attempt {attempt+1}/{max_retries})", file=sys.stderr)
            await asyncio.sleep(wait)
        except Exception as e:
            if document_model and attempt == 0:
                # Structured outputs failed — fall back to unstructured for this model
                print(f"  [{model}] structured parse failed ({e}), retrying unstructured...", file=sys.stderr)
                document_model = None
                continue
            error_text = f"ERROR: {type(e).__name__}: {e}"
            with open(out_path, "w") as f:
                f.write(error_text)
            print(f"  [{model}] failed: {e}", file=sys.stderr)
            return
    error_text = f"ERROR: RateLimitError: exceeded {max_retries} retries"
    with open(out_path, "w") as f:
        f.write(error_text)
    print(f"  [{model}] gave up after {max_retries} retries", file=sys.stderr)


async def run_all(
    models: list[str],
    pages_b64: list[str],
    prompt_text: str,
    out_dir: str,
    page_types: dict[str, str] | None = None,
) -> None:
    client = AsyncOpenAI()
    tasks = []
    for model in models:
        out_path = os.path.join(out_dir, f"{safe_filename(model)}.json")
        tasks.append(query_model(client, model, pages_b64, prompt_text, out_path, page_types))
    await asyncio.gather(*tasks)


def main():
    parser = argparse.ArgumentParser(
        description="Query vision models with a PDF and a prompt, writing results to a per-PDF directory."
    )
    parser.add_argument("pdf_file", help="Path to the PDF file")
    parser.add_argument("prompt_file", help="Path to the text file containing the prompt")
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help="Comma-separated list of models to query (default: all vision models)",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=200,
        help="Resolution for PDF-to-image conversion (default: 200)",
    )
    parser.add_argument(
        "--outdir",
        default=".",
        help="Parent directory for output (default: current directory). Results go in <outdir>/<pdf_stem>/",
    )
    parser.add_argument(
        "--classifications",
        default=None,
        help="Path to form_classifications.json (default: auto-detect next to this script)",
    )
    parser.add_argument(
        "--no-structured",
        action="store_true",
        help="Disable structured outputs even if classifications are available",
    )
    args = parser.parse_args()

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    pdf_stem = os.path.splitext(os.path.basename(args.pdf_file))[0]
    out_dir = os.path.join(args.outdir, pdf_stem)
    os.makedirs(out_dir, exist_ok=True)

    prompt_text = load_prompt(args.prompt_file)

    # Load page classifications for structured outputs
    page_types = None
    if not args.no_structured:
        try:
            classifications = load_classifications(args.classifications)
            page_types = classifications.get(pdf_stem)
            if page_types:
                print(f"Schema:  structured ({', '.join(f'{p}={t}' for p, t in sorted(page_types.items()))})", file=sys.stderr)
            else:
                print(f"Schema:  unstructured (no classification found for {pdf_stem})", file=sys.stderr)
        except FileNotFoundError:
            print("Schema:  unstructured (form_classifications.json not found)", file=sys.stderr)

    print(f"PDF:     {args.pdf_file}", file=sys.stderr)
    print(f"Prompt:  {args.prompt_file}", file=sys.stderr)
    print(f"DPI:     {args.dpi}", file=sys.stderr)
    print(f"Models:  {', '.join(models)}", file=sys.stderr)
    print(f"Out dir: {out_dir}", file=sys.stderr)
    print(f"Converting PDF...", file=sys.stderr)

    pages_b64 = pdf_pages_as_base64(args.pdf_file, dpi=args.dpi)
    print(f"Pages:   {len(pages_b64)}", file=sys.stderr)

    asyncio.run(run_all(models, pages_b64, prompt_text, out_dir, page_types))
    print("All done.", file=sys.stderr)


if __name__ == "__main__":
    main()
