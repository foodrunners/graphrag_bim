# Roadmap & Next Steps

Current branch: `feat/ifcsg-semantic-layer` (GitHub: `https://github.com/foodrunners/graphrag_bim`)

## Done
- [x] **BCA Code on Accessibility 2025 v1.1 (116 pages)** indexed with `gemini-3.8-flash` + `gemini-embedding-2` (`2,807` entities, `4,277` relationships, `767` communities, `cluster_graph.use_lcc: false`).
- [x] **Multi-code starter (`multicode`)** indexed across BCA Accessibility Code, SCDF Fire Code 2023, and BCA Approved Document V7.08.
- [x] **Full CORENET X IFC+SG (Sep 2026, CoP 3.1)** compiled deterministically from `industry-mapping-09-2026.xlsx` across all 7 agencies (`BCA`, `SCDF`, `URA`, `PUB`, `NEA`, `LTA`, `NParks`) — `277` graph nodes, `751` links, `1,112` exact parameters, `1,405` Space Values, `155` SS593 enums — embedded with `gemini-embedding-2` and cross-matched to BCA (`2,738` ranked matches).
- [x] **SCDF Fire Code 2023 (7 Jul 2026 consolidated PDF, 540 pages)** pinned (`01_source/scdf_edition.json`), extracted to `02_evidence/output/scdf/records.jsonl`, initialized for GraphRAG (`03_graphrag/scdf/`), and wired live into the local workbench UI (`http://127.0.0.1:8000`).
- [x] **Obsidian Graph View export** (`_tools/export_obsidian.py`) + color-coded `.obsidian/graph.json`.
- [x] **Portable index backup zip** (`sg_bim_graphrag_output_2026.zip`, `50.89 MB`, zero `.env`/cache) ready for Google Drive.
- [x] **Local Search UI Workbench** (`_tools/ui_app.py` at `http://127.0.0.1:8000`) showing BCA Design Requirements + SCDF Fire Code (540p) + BCA Approved Document V7.08 + LTA Vehicle Parking Code alongside CORENET X IFC+SG Model Requirements.
- [x] **BCA Approved Document V7.08 (85 pages, Oct 2025)** extracted & GPU-embedded via Google Colab (`Tesla T4`, `BAAI/bge-large-en-v1.5`) — `279` entities (`16` Sections, `189` Clauses, `45` Tables, `28` Standards) and `495` relationships (`65` GPU cross-section links).
- [x] **LTA Code of Practice on Vehicle Parking Provision (96 pages, 2019 Rev v1.1 Jan 2024)** extracted & GPU-embedded via Google Colab — `142` entities (`49` Clauses, `46` Geometry Diagrams, `33` Tables, `13` Chapters), `353` links, and `46` cross-agency `LTA <-> BCA Approved Document` matches, exported to Obsidian Vault & wired into `_tools/ui_app.py` (`_tools/colab_gpu_code_indexer.ipynb` saved as reusable template).

- [x] **Interactive Knowledge Graph Explorer & Studio UI** (`_tools/ui_app.py`) — Redesigned into a 3-mode **Singapore BIM Compliance Studio** (Light Architectural Studio + Dark Blueprint themes, 5 real-world design scenario starters, rendered HTML tables, highlighted dimension pills, interactive `<canvas>` Force-Directed Knowledge Graph with PNG export, and Revit/Archicad/IFC4 BIM Modeler Handoff).

## Stage 03 Indexing Options (Choose Track A, Track B, or Track C for Each New Code)
- **Track A — Microsoft GraphRAG (`graphrag index`):** Uses `gemini-3.8-flash` + `gemini-embedding-2` with `max_gleanings: 0`, `max_cluster_size: 25`, `use_lcc: false` (already default in `_tools/prepare.py`). Best when you want Microsoft's `graphrag query --method local|global` CLI and community reports.
- **Track B — Local / Antigravity Builder + `gemini-embedding-2`:** Uses Python parsers + Antigravity review to build the exact same `entities.parquet` & `relationships.parquet` locally (zero chat-API cost), then calls Google's API only for `gemini-embedding-2` (`~$0.01–$0.50`). Mandatory for structured Excel files.
- **Track C — Google Colab Pro+ GPU Builder (`_tools/colab_gpu_code_indexer.ipynb` via `colab-mcp`):** `$0` API token cost. Extracts clauses, structured Markdown tables, and geometry diagrams, embeds on Colab GPU (`T4`/`A100` with `BAAI/bge-large-en-v1.5`), discovers cross-agency semantic links, and syncs clean Parquet bundles directly into this repo.

## Next Steps (In Order — Starting on PC #2)
> **Full Architectural Blueprint:** See [`architecture/AI_QP_ARCHITECT_ROADMAP.md`](architecture/AI_QP_ARCHITECT_ROADMAP.md) for how we turn GraphRAG retrieval into a reasoning **AI Qualified Person (QP) Architect** powered by Google Colab GPUs.

1. **Layer 1 — Add the "AI QP Architect Brief" & Project Context Bar in `_tools/ui_app.py`**
   - Filter out non-applicable clauses (e.g. conventional ramp vs. mechanised car lift), resolve the **strictest governing dimension** across agencies, surface **cross-agency clashes** (e.g. SCDF fire closer vs. BCA `<= 30 N` force), and ask clarifying questions when tables depend on Purpose Group / GFA.
2. **Layer 2 — Batch "Clause & Diagram -> IF/THEN Logic" Compiler on Colab `A100` / `G4` GPU (`$0` API cost)**
   - Run an open-weight 32B–72B Reasoning/Vision model via `vLLM` on Colab GPU to compile prose clauses, tables, and dimension drawings into `05_ifcsg/compiled_qp_rules.parquet` + pre-mined Cross-Agency Clash Playbooks (`04_review/qp_governing_playbooks.json`).
3. **Complete All 7 CORENET X Agencies on Colab `T4` GPU (`_tools/colab_gpu_code_indexer.ipynb`)**
   - Index **NEA COPEH** (toilets & refuse chutes), **URA GFA Handbook**, **PUB Surface Water Drainage**, and **NParks Greenery**.
4. **Layer 3 — Live `.ifc` & `.e57` Model Auto-Checking (`IfcOpenShell` + Colab GPU Raycasting/Blender)**
   - Load real CORENET X `.ifc` models into Stage 05 → Stage 04 and `_tools/ui_app.py` to run automated `GlobalId` pass/fail checks.
5. **Merge `feat/ifcsg-semantic-layer` → `main` on GitHub** (`https://github.com/foodrunners/graphrag_bim`).

## Laptop #2 Quick Setup Checklist
1. `git clone -b feat/ifcsg-semantic-layer https://github.com/foodrunners/graphrag_bim.git`
2. `cd graphrag_bim` → `py -3.12 -m venv .venv` → `.\.venv\Scripts\activate` → `python -m pip install -r requirements.txt`
3. Download both zips from Google Drive into the repo root and unzip in place:
   - `sg_bim_graphrag_output_2026.zip` (`full`, `multicode`, `ifcsg` outputs + cross-match CSVs + SCDF JSONL)
   - `sg_scdf2023_graphrag_output_2026.zip` (`scdf` 540-page output)
4. Run `python _tools/ui_app.py` → open `http://127.0.0.1:8000` (works immediately for `$0`, offline!).
5. Optional: run `python _tools/prepare.py full`, `multicode`, `ifcsg`, `scdf` (only needed if you want local PDFs/Excel + `settings.yaml` to run `graphrag query`), then add `GEMINI_API_KEY` into `.env`.
6. Optional: run `python _tools/export_obsidian.py --scope all` to regenerate Obsidian Graph View notes on Laptop #2.
