# WCS Field Notes Vision Extraction

Scripts for sending scanned WCS fish survey field notes (PDFs) to vision language models and extracting structured JSON data.

## Files

| File | Purpose |
|---|---|
| `query_vision.py` | Send a single PDF to one or more vision models |
| `run_all.sh` | Batch wrapper — runs `query_vision.py` over all WCS PDFs |
| `defaultprompt.txt` | The extraction prompt sent to every model |
| `human_transcriptions.json` | Human-transcribed ground truth (converted from spreadsheet) |
| `compare_results.ipynb` | Notebook for comparing model outputs against human transcriptions |

## query_vision.py

Converts a PDF to images (one per page) and sends them to one or more vision models via the Azure Foundry OpenAI-compatible endpoint. Results are written as JSON files into a subdirectory named after the PDF.

```bash
python query_vision.py <pdf_file> <prompt_file> [options]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--models MODEL1,MODEL2,...` | all default models | Comma-separated list of models |
| `--dpi N` | 200 | Resolution for PDF-to-image conversion |
| `--outdir DIR` | `.` | Parent directory for output; results go in `<outdir>/<WCS-ID>/` |

**Default models:** `DeepSeek-V3.2`, `gpt-4.1`, `gpt-4.1-mini`, `gpt-4o-mini`, `gpt-5`, `o1-mini`

**Examples:**

```bash
# Single file, all default models
python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" defaultprompt.txt

# Single file, specific model, custom output dir
python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" defaultprompt.txt \
    --models gpt-4.1 \
    --outdir results

# Higher resolution
python query_vision.py "/shared/users/FishNotes_Data/WCS field notes/WCS-0005.pdf" defaultprompt.txt \
    --dpi 300
```

**Output:** For each model, a JSON file is written to `<outdir>/<WCS-ID>/<model>.json`. If a model fails (rate limit, unknown model, etc.) the error is written to the JSON file rather than crashing.

**Notes on DPI:** The OpenAI vision pipeline scales images to fit within 2048×2048 and tiles at 512×512. At 200 DPI a letter-size page is ~1700×2200px — close to optimal. Going above ~300 DPI triggers downscaling with no benefit.

## run_all.sh

Runs `query_vision.py` over every `WCS-*.pdf` in the field notes directory, 10 files at a time in parallel. Within each file all models run concurrently.

```bash
bash run_all.sh [options]
```

**Options:**

| Option | Default | Description |
|---|---|---|
| `--outdir DIR` | `results/` | Where to write all results |
| `--skip-existing` | off | Skip any WCS-ID that already has a results folder |
| `--models MODEL1,...` | all default models | Passed through to `query_vision.py` |
| `--dpi N` | 200 | Passed through to `query_vision.py` |

**Examples:**

```bash
# Full run into a named directory
bash run_all.sh --outdir results_run1

# Resume an interrupted run
bash run_all.sh --outdir results_run1 --skip-existing

# Single model run for quick comparison
bash run_all.sh --outdir results_gpt41 --models gpt-4.1

# Log output to a file
bash run_all.sh --outdir results_run1 2>&1 | tee run1.log
```

## Rate limits

The foundry endpoint enforces per-model token rate limits. `query_vision.py` handles 429 errors automatically — it reads the suggested retry delay from the error message and retries up to 5 times with exponential backoff. If a model still fails after 5 retries the error is written to the output file and the run continues.

If rate limits are severe, reduce parallelism by editing `PARALLEL=10` in `run_all.sh`.

## Known model issues

| Model | Status |
|---|---|
| `gpt-4.1`, `gpt-4.1-mini`, `gpt-4o-mini`, `gpt-5`, `o1-mini`, `DeepSeek-V3.2` | Working |
| `gpt-4o` | `unavailable_model` on this endpoint |
| `claude-sonnet-4-6`, `claude-opus-4-6` | Require Anthropic SDK + separate endpoint; not yet configured |
| `Llama-3.2-*-Vision-Instruct` | Reject multi-page PDFs (>1 image per request) |
| `Phi-3.5-vision-instruct` | `unknown_model` on this endpoint |
