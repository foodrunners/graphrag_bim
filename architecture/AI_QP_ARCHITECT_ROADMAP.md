# From Clause Search to "AI Qualified Person (QP) Architect" — Architecture & Colab GPU Blueprint

## 1. The Core Problem We Are Solving Next
Right now, `SG_MultiCode_ICM_GraphRAG` excels at **Grounded Multi-Agency Retrieval** (Law Librarian): it pulls exact clauses, tables, diagrams, and CORENET X `IFC+SG` properties across **BCA Accessibility**, **BCA Approved Document V7.08**, **SCDF Fire Code 2023**, and **LTA Vehicle Parking**.

However, raw retrieval returns *all matching words* without **design reasoning** (e.g., showing robotic car-lift headroom `LTA Cl 3.2.1` alongside conventional basement ramp headroom `LTA Cl 2.1.5`).

To act like a **Senior Singapore Architect / Engineer (QP)**, the system needs a **Reasoning & Rule-Compilation Layer** on top of GraphRAG that performs four engineering steps:
1. **Applicability Filtering:** Discard clauses that do not apply to the building's Purpose Group (I–VIII), GFA, height, or system type (e.g., conventional ramp vs. mechanised car lift).
2. **Governing Envelope Resolution ("Strictest Rule Wins"):** Synthesize competing agency thresholds on the same physical element into **one governing design target** (e.g., LTA `2,200 mm` clear carpark soffit governs over BCA `2,000 mm` general walkway, while SCDF `4,500 mm` applies *only* on fire-engine accessways).
3. **Cross-Agency Clash Detection:** Proactively warn where two agencies pull in opposite physical directions (e.g., **SCDF** fire-rated self-closing lobby door vs. **BCA Accessibility** `<= 30 N` opening force → specify cam-action low-resistance closer or fire-alarm-linked electromagnetic hold-open).
4. **Interactive Context Clarification:** When a code table depends on missing project parameters (Purpose Group, occupancy load, sprinklered vs. non-sprinklered), ask the designer 1–2 targeted questions and resolve the exact table cell.

---

## 2. Three-Layer Implementation Plan (Starting on PC #2)

```text
┌────────────────────────────────────────────────────────────────────────────┐
│ LAYER 3: 3D BIM & Point-Cloud Auto-Checker (IfcOpenShell + Open3D GPU)     │
│   • Reads actual .ifc / .e57 elements (Door widths, Ramp slopes, Headroom) │
│   • Evaluates against Layer 2 rules -> Red/Green Pass/Fail per GlobalId    │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▲
┌─────────────────────────────────────┴──────────────────────────────────────┐
│ LAYER 2: Pre-Compiled QP Logic & Clash Matrix (Built on Colab GPU, $0 API) │
│   • Structured IF/THEN JSON rules compiled from prose clauses, tables,     │
│     and clearance diagrams (`05_ifcsg/compiled_qp_rules.parquet`)          │
│   • Pre-mined Cross-Agency Clash & Governing Envelope cards                │
└─────────────────────────────────────┬──────────────────────────────────────┘
                                      ▲
┌─────────────────────────────────────┴──────────────────────────────────────┐
│ LAYER 1: Live "AI QP Design Brief" Panel at Top of `_tools/ui_app.py`      │
│   • Synthesizes retrieved GraphRAG clauses into:                           │
│     1) Governing Design Numbers  2) Clash Alerts  3) Filtered-Out Clauses  │
│     4) Missing Project Questions  5) Clickable Clause Citations Below      │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 3. How We Utilize Google Colab Pro+ GPUs (` Spin Up -> Crunch -> Turn Off `)

Core principle: **Never leave a Colab GPU idling as a 24/7 chat server.** Instead, use Colab GPUs as an **offline AI Manufacturing Plant** (`$0` per-token API fees), then commit the compiled intelligence into this repo so `_tools/ui_app.py` runs fast and free on any PC!

| Colab GPU Job | Recommended GPU | What It Does | Output Saved Back to Repo / Drive |
| :--- | :--- | :--- | :--- |
| **Job A: Remaining CORENET X Agency Indexing** (`NEA COPEH`, `URA GFA`, `PUB Drainage`, `NParks`) | **`T4` (16 GB)** *(~1.8 CU/hr — highest efficiency)* | Runs `_tools/colab_gpu_code_indexer.ipynb` + Vision table/diagram parsing to complete all 7 CORENET X agencies. | `03_graphrag/{nea,ura,pub,nparks}/output/*.parquet` |
| **Job B: Batch "Prose & Diagram -> IF/THEN Logic" Compiler** *(Layer 2)* | **`A100` (80 GB)** or **`G4` (96 GB Blackwell)** | Runs `vLLM` with a 32B–72B Open-Weight Reasoning + Vision LLM (`Qwen2.5-VL` / `DeepSeek-R1-Distill` / `Gemma`) across thousands of clauses, tables, and dimension drawings to extract structured `IF/THEN` JSON parameters (`applies_when`, `min_mm`, `measured_to`, `exceptions`). | `05_ifcsg/compiled_qp_rules.parquet` & expanded `05_ifcsg/bridge.json` |
| **Job C: Cross-Agency Clash & Governing Matrix Pre-Miner** *(Layers 1 & 2)* | **`A100` / `H100` (80 GB)** | Systematically cross-examines all 86 CORENET X BIM components (`Door`, `Ramp`, `Stair`, `WC`, `Carpark`, `Lift`, `Refuse Chute`) across all agencies in batch, pre-writing vetted **QP Synthesis & Clash Cards** so common design questions answer instantly offline in `ui_app.py`. | `04_review/qp_governing_playbooks.json` |
| **Job D: Fine-Tune a Custom `SG-QP-Architect` LoRA Adapter** *(Optional)* | **`A100` / `G4`** (`Unsloth` QLoRA, ~1–2 hrs) | Trains a compact 7B–14B open-weight model specifically on Singapore multi-code compliance traces + `IFC+SG` mappings; exports quantized `.gguf` weights to Google Drive (`20 TB`). | Custom `.gguf` / LoRA weights on Google Drive for local Ollama or private Colab sessions |
| **Job E: Heavy 3D `.ifc` / `.e57` Clearance Raycasting & Blender Renders** *(Layer 3)* | **`G4` / `A100` / `T4`** | Batch-checks large `.ifc` models or `.e57` scans (`2,200 mm` soffit raycasting under MEP pipes/ducts, `1,500 mm` wheelchair turning circles) + renders 4K visual clash highlights in headless Blender (`IfcOpenShell`). | Pass/Fail compliance report + 4K clash snapshots |

---

## 4. Concrete Next Execution Steps on PC #2

1. **Step 1 (Immediate UI Upgrade — Layer 1):**
   - Add a **Project Context Bar** at the top of `_tools/ui_app.py` (*Purpose Group I–VIII*, *Building Type*, *Carpark Type: Conventional vs. Mechanised*, *Sprinklered: Yes/No*).
   - Add `/api/ask-qp` endpoint + top **"AI QP Architect Brief"** card above the raw clauses (using Gemini API for live ad-hoc questions + instant cached Playbooks from Job C).
2. **Step 2 (Colab GPU Batch Run — Job B & Job C on `A100`):**
   - Build `_tools/colab_qp_rule_compiler.ipynb` and run it via `colab-mcp` on an `A100` GPU to pre-compile structured `IF/THEN` thresholds and Cross-Agency Clash Playbooks across `BCA + AD + SCDF + LTA`, then disconnect runtime immediately.
3. **Step 3 (Colab GPU Agency Expansion — Job A on `T4`):**
   - Index **NEA COPEH** (toilets + bin centres) and **PUB / URA** codes using `_tools/colab_gpu_code_indexer.ipynb`.
4. **Step 4 (Live `.ifc` Model Checker — Layer 3):**
   - Wire `IfcOpenShell` upload into `_tools/ui_app.py` to test real `.ifc` doors, ramps, stairs, and carpark soffits against the compiled QP rules.
