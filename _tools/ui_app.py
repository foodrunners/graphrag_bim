"""Local web UI for searching Singapore design codes (BCA COA + Multi-Code) alongside CORENET X IFC+SG BIM rules."""

import argparse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlparse

import pandas as pd

from ifcsg_bridge import load_bridge
from multicode import read_graph
from watch_index import ascii_bar, read_index_status

ROOT = Path(__file__).resolve().parents[1]
FULL_OUT = ROOT / "03_graphrag" / "full" / "output"
SCDF_OUT = ROOT / "03_graphrag" / "scdf" / "output"
AD_OUT = ROOT / "03_graphrag" / "ad" / "output"
LTA_OUT = ROOT / "03_graphrag" / "lta_parking" / "output"
IFCSG_OUT = ROOT / "03_graphrag" / "ifcsg" / "output"
SCDF_JSONL = ROOT / "02_evidence" / "output" / "scdf" / "records.jsonl"
AD_JSONL = ROOT / "02_evidence" / "output" / "ad" / "records.jsonl"
LTA_JSONL = ROOT / "02_evidence" / "output" / "lta_parking" / "records.jsonl"
MATCHES_CSV = ROOT / "05_ifcsg" / "output" / "bca_to_ifcsg_matches.csv"
SCDF_MATCHES_CSV = ROOT / "05_ifcsg" / "output" / "scdf_to_ifcsg_matches.csv"
LTA_AD_MATCHES_CSV = (
    ROOT / "05_ifcsg" / "output" / "lta_to_bca_ad_matches.csv"
    if (ROOT / "05_ifcsg" / "output" / "lta_to_bca_ad_matches.csv").is_file()
    else LTA_OUT / "lta_to_bca_ad_matches.csv"
)
BCA_PDF_URL = "https://file.go.gov.sg/bca-coa2025.pdf"
AD_PDF_URL = "https://isomer-user-content.by.gov.sg/338/9b829cff-5743-47b1-8fbf-b4c8f426d6df/approved-document-v7-07.pdf"
LTA_PDF_URL = "https://www.lta.gov.sg/content/dam/ltagov/industry_innovations/industry_matters/development_construction_resources/vehicle_parking/pdf/cop_on_vehicle_parking_provision_in_development_proposals_2019_edition.pdf"
SCDF_PDF_URL = "https://www.scdf.gov.sg/docs/default-source/firecode-whole-document-with-annotations/firecode_full_latest_07jul2026.pdf?sfvrsn=a794fc8b_0"

SYNONYMS = {
    "toilet": [
        "toilet", "water closet", "wc", "washroom", "awc", "lwc", "sanitary",
        "cubicle", "urinal", "bidet", "wash basin", "grab bar", "emergency assistance",
        "visualalarm", "largeraccessible", "watercloset",
    ],
    "washroom": [
        "washroom", "toilet", "water closet", "wc", "awc", "lwc", "sanitary",
        "wash basin", "grab bar", "emergency assistance", "visualalarm", "largeraccessible", "watercloset",
    ],
    "wc": ["wc", "water closet", "watercloset", "washroom", "toilet", "awc", "lwc", "cubicle"],
    "ramp": ["ramp", "gradient", "kerb ramp", "flaredkerbramp", "landing", "slope", "handrail", "steprampaccess"],
    "slope": ["slope", "gradient", "ramp", "kerb ramp", "landing", "1:12"],
    "door": ["door", "doorway", "clearwidth", "clear width", "opening", "gate", "poweroperated", "fireexit", "selfclosing"],
    "exit": ["exit", "fire exit", "fireexit", "means of escape", "exit staircase", "door", "clear width"],
    "lift": ["lift", "elevator", "passenger lift", "platform lift", "stairlift", "transportelement"],
    "elevator": ["lift", "elevator", "passenger lift", "platform lift", "transportelement"],
    "alarm": ["alarm", "emergency push-button", "pull-cord", "visualalarm", "sounder", "fire alarm", "assistance alarm"],
    "stair": ["stair", "staircase", "step", "handrail", "tgsi", "nosing", "railing"],
    "staircase": ["stair", "staircase", "step", "handrail", "tgsi", "nosing", "railing"],
    "parking": ["parking", "carpark", "car park", "parking lot", "alighting", "boarding", "headroom", "aisle"],
    "carpark": ["carpark", "parking", "car park", "parking lot", "headroom", "driveway", "aisle", "ramp"],
    "headroom": ["headroom", "height clearance", "ceiling height", "2200mm", "2.2 metres", "soffit", "underside"],
    "shower": ["shower", "asf", "shower seat", "sanitary"],
    "basin": ["wash basin", "washhandbasin", "basin", "tap", "mirror"],
    "railing": ["railing", "handrail", "grab bar", "guardrail", "barrier", "bollard"],
    "handrail": ["handrail", "railing", "grab bar", "guardrail", "ramp", "staircase"],
    "barrier": ["barrier", "guardrail", "parapet", "railing", "handrail", "bollard"],
    "refuse": ["refuse", "chute", "recyclables", "food waste", "waste"],
    "drain": ["drain", "culvert", "pipe", "duct", "gutter", "grating", "interceptor", "pump"],
    "disabled": ["accessible", "barrier free", "barrierfreeaccessibility", "wheelchair", "ambulant"],
    "wheelchair": ["accessible", "wheelchair", "barrier free", "barrierfreeaccessibility", "turning", "clear floor"],
}


def clean_entity_desc(text):
    """Strip GraphRAG extraction delimiter noise such as <|COMPLETE|> tuples."""
    s = str(text or "")
    if "<|" in s:
        s = re.split(r"\)\s*<\|COMPLETE\|>|<\|COMPLETE\|>|<\|", s)[0]
    return s.strip().strip('"')


def expand_terms(query):
    raw = [t.strip().casefold() for t in re.split(r"[,;/\s]+", query) if len(t.strip()) >= 2]
    expanded = []
    seen = set()
    for token in raw:
        if token not in seen:
            expanded.append(token)
            seen.add(token)
        for key, syns in SYNONYMS.items():
            if token == key or token in syns[:2]:
                for s in syns:
                    if s not in seen:
                        expanded.append(s)
                        seen.add(s)
    return raw, expanded


class ComplianceStore:
    """In-memory index over BCA 116-page GraphRAG, multicode, and CORENET X IFC+SG Parquet tables."""

    def __init__(self):
        self.bca_entities = pd.read_parquet(FULL_OUT / "entities.parquet")
        self.bca_rels = pd.read_parquet(FULL_OUT / "relationships.parquet")
        self.bca_docs = pd.read_parquet(FULL_OUT / "documents.parquet")
        self.bca_units = pd.read_parquet(FULL_OUT / "text_units.parquet")

        self.ifc_entities = pd.read_parquet(IFCSG_OUT / "entities.parquet")
        self.ifc_params = pd.read_parquet(IFCSG_OUT / "parameters.parquet")
        self.ifc_space_values = pd.read_parquet(IFCSG_OUT / "space_values.parquet")

        self.bridge = load_bridge()
        self.mc_records, self.mc_labels, self.mc_topics, self.mc_links = read_graph()
        self.auto_matches = pd.read_csv(MATCHES_CSV) if MATCHES_CSV.is_file() else pd.DataFrame()
        self.scdf_matches = pd.read_csv(SCDF_MATCHES_CSV) if SCDF_MATCHES_CSV.is_file() else pd.DataFrame()
        self.scdf_pages = []
        if SCDF_JSONL.is_file():
            self.scdf_pages = [
                json.loads(line)
                for line in SCDF_JSONL.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        self.scdf_entities = pd.read_parquet(SCDF_OUT / "entities.parquet") if (SCDF_OUT / "entities.parquet").is_file() else pd.DataFrame()
        self.scdf_rels = pd.read_parquet(SCDF_OUT / "relationships.parquet") if (SCDF_OUT / "relationships.parquet").is_file() else pd.DataFrame()
        self.scdf_unit_page = {}
        self.scdf_neighbors = defaultdict(list)
        self.scdf_by_title = {}
        if not self.scdf_entities.empty and (SCDF_OUT / "documents.parquet").is_file():
            scdf_docs = pd.read_parquet(SCDF_OUT / "documents.parquet")
            scdf_units = pd.read_parquet(SCDF_OUT / "text_units.parquet")
            sdoc_page = {}
            for r in scdf_docs.itertuples(index=False):
                m = re.search(r"p\.\s*(\d+)", str(r.title))
                sdoc_page[str(r.id)] = int(m.group(1)) if m else None
            for r in scdf_units.itertuples(index=False):
                self.scdf_unit_page[str(r.id)] = sdoc_page.get(str(r.document_id))
            stype_map = dict(zip(self.scdf_entities["title"].astype(str), self.scdf_entities["type"].astype(str)))
            for r in self.scdf_rels.itertuples(index=False):
                src, tgt = str(r.source), str(r.target)
                self.scdf_neighbors[src].append({"title": tgt, "type": stype_map.get(tgt, "")})
                self.scdf_neighbors[tgt].append({"title": src, "type": stype_map.get(src, "")})
            for r in self.scdf_entities.itertuples(index=False):
                t = str(r.title)
                pages = sorted({
                    self.scdf_unit_page[str(uid)]
                    for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                    if str(uid) in self.scdf_unit_page and self.scdf_unit_page[str(uid)] is not None
                })
                self.scdf_by_title[t] = {
                    "title": t,
                    "type": str(r.type),
                    "degree": int(r.degree),
                    "description": clean_entity_desc(r.description),
                    "pages": pages,
                    "pdf_url": f"{SCDF_PDF_URL}#page={pages[0]}" if pages else None,
                }

        # Load Colab GPU scopes: BCA Approved Document (ad) + LTA Vehicle Parking (lta_parking)
        self.ad_entities = pd.read_parquet(AD_OUT / "entities.parquet") if (AD_OUT / "entities.parquet").is_file() else pd.DataFrame()
        self.ad_rels = pd.read_parquet(AD_OUT / "relationships.parquet") if (AD_OUT / "relationships.parquet").is_file() else pd.DataFrame()
        self.ad_unit_page = {}
        self.ad_neighbors = defaultdict(list)
        self.ad_by_title = {}
        if not self.ad_entities.empty and (AD_OUT / "documents.parquet").is_file():
            ad_docs = pd.read_parquet(AD_OUT / "documents.parquet")
            ad_units = pd.read_parquet(AD_OUT / "text_units.parquet")
            adoc_page = {
                str(r.id): (int(m.group(1)) if (m := re.search(r"p\.\s*(\d+)", str(r.title))) else None)
                for r in ad_docs.itertuples(index=False)
            }
            for r in ad_units.itertuples(index=False):
                doc_ids = r.document_ids if r.document_ids is not None else []
                first_doc = str(doc_ids[0]) if len(doc_ids) else ""
                self.ad_unit_page[str(r.id)] = adoc_page.get(first_doc)
            for r in self.ad_rels.itertuples(index=False):
                src, tgt, desc = str(r.source), str(r.target), str(r.description or "")
                self.ad_neighbors[src].append({"title": tgt, "desc": desc})
                self.ad_neighbors[tgt].append({"title": src, "desc": desc})
            for r in self.ad_entities.itertuples(index=False):
                t = str(r.title)
                pages = sorted({
                    self.ad_unit_page[str(uid)]
                    for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                    if str(uid) in self.ad_unit_page and self.ad_unit_page[str(uid)] is not None
                })
                self.ad_by_title[t] = {
                    "title": t,
                    "type": str(r.type),
                    "degree": int(r.degree),
                    "description": clean_entity_desc(r.description),
                    "pages": pages,
                    "pdf_url": f"{AD_PDF_URL}#page={pages[0]}" if pages else None,
                }

        self.lta_entities = pd.read_parquet(LTA_OUT / "entities.parquet") if (LTA_OUT / "entities.parquet").is_file() else pd.DataFrame()
        self.lta_rels = pd.read_parquet(LTA_OUT / "relationships.parquet") if (LTA_OUT / "relationships.parquet").is_file() else pd.DataFrame()
        self.lta_unit_page = {}
        self.lta_neighbors = defaultdict(list)
        self.lta_by_title = {}
        if not self.lta_entities.empty and (LTA_OUT / "documents.parquet").is_file():
            lta_docs = pd.read_parquet(LTA_OUT / "documents.parquet")
            lta_units = pd.read_parquet(LTA_OUT / "text_units.parquet")
            ldoc_page = {
                str(r.id): (int(m.group(1)) if (m := re.search(r"p\.\s*(\d+)", str(r.title))) else None)
                for r in lta_docs.itertuples(index=False)
            }
            for r in lta_units.itertuples(index=False):
                doc_ids = r.document_ids if r.document_ids is not None else []
                first_doc = str(doc_ids[0]) if len(doc_ids) else ""
                self.lta_unit_page[str(r.id)] = ldoc_page.get(first_doc)
            for r in self.lta_rels.itertuples(index=False):
                src, tgt, desc = str(r.source), str(r.target), str(r.description or "")
                self.lta_neighbors[src].append({"title": tgt, "desc": desc})
                self.lta_neighbors[tgt].append({"title": src, "desc": desc})
            for r in self.lta_entities.itertuples(index=False):
                t = str(r.title)
                pages = sorted({
                    self.lta_unit_page[str(uid)]
                    for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                    if str(uid) in self.lta_unit_page and self.lta_unit_page[str(uid)] is not None
                })
                self.lta_by_title[t] = {
                    "title": t,
                    "type": str(r.type),
                    "degree": int(r.degree),
                    "description": clean_entity_desc(r.description),
                    "pages": pages,
                    "pdf_url": f"{LTA_PDF_URL}#page={pages[0]}" if pages else None,
                }

        self.lta_ad_map = defaultdict(list)
        if LTA_AD_MATCHES_CSV.is_file():
            lad_df = pd.read_csv(LTA_AD_MATCHES_CSV)
            for r in lad_df.itertuples(index=False):
                self.lta_ad_map[str(r.lta_entity)].append({"ad_entity": str(r.ad_entity), "score": float(r.cosine_score)})

        # Pre-index text_unit_id -> PDF page number
        doc_page = {}
        for r in self.bca_docs.itertuples(index=False):
            m = re.search(r"p\.\s*(\d+)", str(r.title))
            doc_page[str(r.id)] = int(m.group(1)) if m else None
        self.unit_page = {}
        for r in self.bca_units.itertuples(index=False):
            self.unit_page[str(r.id)] = doc_page.get(str(r.document_id))

        # Pre-index BCA entity adjacency & lookup
        self.bca_neighbors = defaultdict(list)
        ent_type_map = dict(zip(self.bca_entities["title"].astype(str), self.bca_entities["type"].astype(str)))
        for r in self.bca_rels.itertuples(index=False):
            src, tgt, desc = str(r.source), str(r.target), str(r.description or "")
            self.bca_neighbors[src].append({"title": tgt, "type": ent_type_map.get(tgt, ""), "desc": desc})
            self.bca_neighbors[tgt].append({"title": src, "type": ent_type_map.get(src, ""), "desc": desc})

        self.bca_by_title = {}
        for r in self.bca_entities.itertuples(index=False):
            t = str(r.title)
            pages = self._pages_for_entity(r.text_unit_ids)
            self.bca_by_title[t] = {
                "title": t,
                "type": str(r.type),
                "degree": int(r.degree),
                "description": clean_entity_desc(r.description),
                "pages": pages,
                "pdf_url": f"{BCA_PDF_URL}#page={pages[0]}" if pages else None,
            }

        # Pre-index Code -> IFC+SG AI vector links for graph building
        self.bca_to_ifc_links = defaultdict(list)
        if not self.auto_matches.empty:
            col = "code_entity" if "code_entity" in self.auto_matches.columns else "bca_entity"
            sub_a = self.auto_matches[(self.auto_matches["cosine_score"] >= 0.70) & (self.auto_matches["rank"] <= 2)]
            for r in sub_a.itertuples(index=False):
                self.bca_to_ifc_links[str(getattr(r, col))].append((str(r.ifcsg_title), float(r.cosine_score)))

        self.scdf_to_ifc_links = defaultdict(list)
        if not self.scdf_matches.empty:
            sub_s = self.scdf_matches[(self.scdf_matches["cosine_score"] >= 0.72) & (self.scdf_matches["rank"] <= 2)]
            for r in sub_s.itertuples(index=False):
                self.scdf_to_ifc_links[str(r.code_entity)].append((str(r.ifcsg_title), float(r.cosine_score)))

        self.stats = {
            "bca_pages": len(self.bca_docs),
            "bca_entities": len(self.bca_entities),
            "bca_relationships": len(self.bca_rels),
            "scdf_pages": len(self.scdf_pages),
            "scdf_entities": len(self.scdf_entities),
            "ad_entities": len(self.ad_entities),
            "lta_entities": len(self.lta_entities),
            "ifcsg_components": int((self.ifc_entities["type"] == "COMPONENT").sum()),
            "ifcsg_entities": int((self.ifc_entities["type"] == "IFC_ENTITY").sum()),
            "ifcsg_psets": int((self.ifc_entities["type"] == "PROPERTY_SET").sum()),
            "ifcsg_parameters": len(self.ifc_params),
            "ifcsg_space_values": len(self.ifc_space_values),
            "agencies": sorted({a for a in self.ifc_params["agency"].unique() if a}),
        }

    def _pages_for_entity(self, text_unit_ids):
        pages = sorted({
            self.unit_page[str(uid)]
            for uid in (text_unit_ids if text_unit_ids is not None else [])
            if str(uid) in self.unit_page and self.unit_page[str(uid)] is not None
        })
        return pages

    def lookup_entity(self, scope, title):
        """Return full entity record for the slide-over Clause Inspector."""
        t = str(title or "").strip()
        # Strip trailing score e.g. 'AD Clause C.3.2.2 (0.766)'
        t = re.sub(r"\s*\(\d+\.\d+\)\s*$", "", t)
        if scope == "BCA_AD" or t in self.ad_by_title:
            item = self.ad_by_title.get(t)
            if item:
                return {**item, "agency_key": "BCA_AD", "agency_label": "BCA Approved Document V7.08"}
        if scope == "LTA" or t in self.lta_by_title:
            item = self.lta_by_title.get(t)
            if item:
                return {**item, "agency_key": "LTA", "agency_label": "LTA Vehicle Parking"}
        if scope == "BCA_COA" or t in self.bca_by_title:
            item = self.bca_by_title.get(t)
            if item:
                return {**item, "agency_key": "BCA_COA", "agency_label": "BCA Accessibility 2025"}
        if scope == "SCDF" or t in self.scdf_by_title:
            item = self.scdf_by_title.get(t)
            if item:
                return {**item, "agency_key": "SCDF", "agency_label": "SCDF Fire Code 2023"}
        return None

    def _score_blob(self, text, raw_terms, expanded_terms):
        low = str(text).casefold()
        score = 0.0
        for t in raw_terms:
            if t in low:
                score += 3.0
        for t in expanded_terms:
            if t not in raw_terms and t in low:
                score += 1.2
        return score

    def _build_search_graph(
        self,
        query,
        bridge_checks,
        multicode_hits,
        bca_clauses,
        bca_measurements,
        bca_objects,
        ad_clauses,
        lta_clauses,
        scdf_clauses,
        scdf_hits,
        top_components,
    ):
        """Build an interactive multi-agency Knowledge Graph {nodes, edges} for the active query."""
        nodes = {}
        edges = {}
        kind_rank = {"cross_agency": 4, "bim_link": 3, "code_rel": 2, "query_match": 1}

        def short_label(txt, max_len=28):
            s = str(txt or "").strip()
            s = re.sub(r"^(BCA|SCDF)\s+", "", s)
            return s if len(s) <= max_len else s[: max_len - 1].rstrip() + "…"

        def add_node(nid, label, full_title, group, agency_label, ntype, weight=4.0, description="", pages=None, pdf_url=None, meta=None):
            if nid not in nodes:
                nodes[nid] = {
                    "id": nid,
                    "label": short_label(label),
                    "full_title": str(full_title or label),
                    "group": group,
                    "agency_label": agency_label,
                    "type": ntype,
                    "weight": round(float(weight), 2),
                    "description": clean_entity_desc(description),
                    "pages": list(pages or []),
                    "pdf_url": pdf_url,
                    "meta": meta or {},
                }
            else:
                nodes[nid]["weight"] = max(nodes[nid]["weight"], round(float(weight), 2))
            return nid

        def add_edge(u, v, kind="code_rel", label="", weight=1.0):
            if not u or not v or u == v or u not in nodes or v not in nodes:
                return
            key = (u, v) if u < v else (v, u)
            prev = edges.get(key)
            if prev is None or kind_rank.get(kind, 0) > kind_rank.get(prev["kind"], 0):
                edges[key] = {
                    "source": u,
                    "target": v,
                    "kind": kind,
                    "label": label,
                    "weight": round(float(weight), 2),
                }

        hub_id = add_node(
            "hub:query",
            label=f'“{query.strip()}”',
            full_title=f'Search Focus: “{query.strip()}”',
            group="HUB",
            agency_label="Multi-Agency Search Hub",
            ntype="SEARCH_TOPIC",
            weight=10.0,
            description=(
                f"Central compliance concept connecting BCA Accessibility 2025, BCA Approved Document V7.08, "
                f"LTA Vehicle Parking, SCDF Fire Code 2023, and CORENET X IFC+SG BIM components for “{query.strip()}”."
            ),
        )

        # 1. Verified Bridge Checks
        chk_ids = []
        for chk in bridge_checks[:6]:
            is_scdf = chk["authority"] == "SCDF"
            grp = "SCDF" if is_scdf else "BCA_COA"
            ag_lbl = "SCDF Fire Code 2023" if is_scdf else "BCA Accessibility 2025"
            nid = add_node(
                f"chk:{chk['check_id']}",
                label=f"{chk['check_id']} · {chk['code_ref']}",
                full_title=f"{chk['check_id']}: {chk['title']}",
                group=grp,
                agency_label=ag_lbl,
                ntype="VERIFIED_CHECK",
                weight=7.6,
                description=f"Applies when: {chk['applies_when']}\n\nVerification: {chk['measurement_basis']}",
                pages=[chk["pdf_page"]] if chk.get("pdf_page") else [],
                pdf_url=chk.get("pdf_url"),
                meta={
                    "code_ref": chk["code_ref"],
                    "ifc_class": chk["ifc_class"],
                    "evaluation_method": chk["evaluation_method"],
                    "threshold": chk["threshold"],
                    "unit": chk.get("unit", ""),
                },
            )
            chk_ids.append((nid, chk))
            add_edge(hub_id, nid, "query_match", "Verified check", 1.5)

        # 2. Multi-Code Curated Cross-Agency Clauses
        mc_node_map = {}
        for mc in multicode_hits[:6]:
            auth = mc["authority"]
            grp = "SCDF" if auth == "SCDF" else ("BCA_AD" if "Approved" in mc.get("edition", "") else "BCA_COA")
            ag_lbl = (
                "SCDF Fire Code 2023" if grp == "SCDF"
                else ("BCA Approved Document V7.08" if grp == "BCA_AD" else "BCA Accessibility 2025")
            )
            nid = add_node(
                f"mc:{mc['id']}",
                label=f"{auth} {mc['code_ref']}",
                full_title=f"{auth} Clause {mc['code_ref']} ({mc['edition']})",
                group=grp,
                agency_label=ag_lbl,
                ntype="CROSS_CODE_CLAUSE",
                weight=7.0,
                description=f"Applies when: {mc['applies_when']}\n\n{mc['text']}",
                pages=[],
                pdf_url=mc.get("source_url"),
                meta={"source_locator": mc.get("source_locator", "")},
            )
            mc_node_map[mc["id"]] = (nid, grp)
            add_edge(hub_id, nid, "query_match", "Cross-code rule", 1.4)

        # Connect multicode clauses sharing topics/systems or citing each other
        by_target = defaultdict(list)
        for lk in self.mc_links:
            fid, tid, rel = lk["from_id"], lk["to_id"], lk["relation"]
            if fid in mc_node_map and tid in mc_node_map:
                n1, g1 = mc_node_map[fid]
                n2, g2 = mc_node_map[tid]
                add_edge(n1, n2, "cross_agency" if g1 != g2 else "code_rel", rel.replace("_", " "), 2.4)
            if fid in mc_node_map:
                by_target[tid].append((mc_node_map[fid][0], mc_node_map[fid][1], rel))
        for tid, members in by_target.items():
            for idx in range(len(members)):
                for jdx in range(idx + 1, len(members)):
                    n1, g1, _ = members[idx]
                    n2, g2, _ = members[jdx]
                    tlabel = self.mc_labels.get(tid, tid.split(":")[-1].replace("-", " "))
                    add_edge(
                        n1,
                        n2,
                        "cross_agency" if g1 != g2 else "code_rel",
                        f"Shared: {tlabel}",
                        2.5 if g1 != g2 else 1.7,
                    )

        # 3. BCA Accessibility 2025 Clauses + Key Measurements/Objects
        bca_title_to_nid = {}
        for idx, item in enumerate(bca_clauses[:7]):
            nid = add_node(
                f"bca:{item['title']}",
                label=item["title"],
                full_title=item["title"],
                group="BCA_COA",
                agency_label="BCA Accessibility 2025",
                ntype=item["type"],
                weight=6.8 - idx * 0.25,
                description=item["description"],
                pages=item["pages"],
                pdf_url=item["pdf_url"],
            )
            bca_title_to_nid[item["title"]] = nid
            if idx < 5:
                add_edge(hub_id, nid, "query_match", "BCA Accessibility", 1.2)

        for item in (bca_measurements[:3] + bca_objects[:2]):
            nid = add_node(
                f"bca:{item['title']}",
                label=item["title"],
                full_title=item["title"],
                group="BCA_COA",
                agency_label="BCA Accessibility 2025",
                ntype=item["type"],
                weight=5.0,
                description=item["description"],
                pages=item["pages"],
                pdf_url=item["pdf_url"],
            )
            bca_title_to_nid[item["title"]] = nid

        for t1, n1 in list(bca_title_to_nid.items()):
            linked = False
            for nbr in self.bca_neighbors.get(t1, []):
                t2 = nbr["title"]
                if t2 in bca_title_to_nid:
                    add_edge(n1, bca_title_to_nid[t2], "code_rel", "BCA Graph Link", 1.8)
                    linked = True
            if not linked:
                add_edge(hub_id, n1, "query_match", "BCA Accessibility", 1.0)

        # 4. BCA Approved Document V7.08 Clauses
        ad_title_to_nid = {}
        for idx, item in enumerate(ad_clauses[:6]):
            nid = add_node(
                f"ad:{item['title']}",
                label=item["title"],
                full_title=item["title"],
                group="BCA_AD",
                agency_label="BCA Approved Document V7.08",
                ntype=item["type"],
                weight=6.8 - idx * 0.25,
                description=item["description"],
                pages=item["pages"],
                pdf_url=item["pdf_url"],
            )
            ad_title_to_nid[item["title"]] = nid
            if idx < 5:
                add_edge(hub_id, nid, "query_match", "BCA Approved Doc", 1.2)

        # 5. LTA Vehicle Parking Clauses + Cross-Agency GPU Bridges to BCA Approved Document
        lta_title_to_nid = {}
        for idx, item in enumerate(lta_clauses[:6]):
            nid = add_node(
                f"lta:{item['title']}",
                label=item["title"],
                full_title=item["title"],
                group="LTA",
                agency_label="LTA Vehicle Parking",
                ntype=item["type"],
                weight=6.8 - idx * 0.25,
                description=item["description"],
                pages=item["pages"],
                pdf_url=item["pdf_url"],
            )
            lta_title_to_nid[item["title"]] = nid
            if idx < 5:
                add_edge(hub_id, nid, "query_match", "LTA Parking", 1.2)

            # Pull Cross-Agency GPU Semantic Links into the graph!
            for m in self.lta_ad_map.get(item["title"], [])[:2]:
                ad_t = m["ad_entity"]
                sc = m["score"]
                if sc >= 0.65 and ad_t in self.ad_by_title:
                    if ad_t not in ad_title_to_nid and len(ad_title_to_nid) < 9:
                        ad_rec = self.ad_by_title[ad_t]
                        ad_nid = add_node(
                            f"ad:{ad_t}",
                            label=ad_t,
                            full_title=ad_t,
                            group="BCA_AD",
                            agency_label="BCA Approved Document V7.08",
                            ntype=ad_rec["type"],
                            weight=5.8,
                            description=ad_rec["description"],
                            pages=ad_rec["pages"],
                            pdf_url=ad_rec["pdf_url"],
                        )
                        ad_title_to_nid[ad_t] = ad_nid
                    if ad_t in ad_title_to_nid:
                        add_edge(
                            nid,
                            ad_title_to_nid[ad_t],
                            "cross_agency",
                            f"Cross-Agency GPU Match ({sc:.2f})",
                            2.8,
                        )

        # Intra-AD & Intra-LTA GraphRAG edges
        for t1, n1 in list(ad_title_to_nid.items()):
            for nbr in self.ad_neighbors.get(t1, []):
                t2 = nbr["title"]
                if t2 in ad_title_to_nid:
                    add_edge(n1, ad_title_to_nid[t2], "code_rel", "AD Section/GPU Link", 1.8)
        for t1, n1 in list(lta_title_to_nid.items()):
            for nbr in self.lta_neighbors.get(t1, []):
                t2 = nbr["title"]
                if t2 in lta_title_to_nid:
                    add_edge(n1, lta_title_to_nid[t2], "code_rel", "LTA Chapter/GPU Link", 1.8)

        # 6. SCDF Fire Code 2023 Clauses (with PDF page fallback)
        scdf_title_to_nid = {}
        for idx, item in enumerate(scdf_clauses[:6]):
            nid = add_node(
                f"scdf:{item['title']}",
                label=item["title"],
                full_title=item["title"],
                group="SCDF",
                agency_label="SCDF Fire Code 2023",
                ntype=item["type"],
                weight=6.6 - idx * 0.25,
                description=item["description"],
                pages=item["pages"],
                pdf_url=item["pdf_url"],
            )
            scdf_title_to_nid[item["title"]] = nid
            if idx < 4:
                add_edge(hub_id, nid, "query_match", "SCDF Fire Code", 1.2)

        if not scdf_title_to_nid and scdf_hits:
            for idx, p in enumerate(scdf_hits[:4]):
                lbl = p.get("code_ref") or f"SCDF p. {p.get('page')}"
                nid = add_node(
                    f"scdf_page:{p.get('page')}:{idx}",
                    label=lbl,
                    full_title=f"SCDF {lbl} — {p.get('chapter', '')}",
                    group="SCDF",
                    agency_label="SCDF Fire Code 2023",
                    ntype="FIRE_CLAUSE",
                    weight=5.8,
                    description=p.get("snippet", ""),
                    pages=[p["page"]] if p.get("page") else [],
                    pdf_url=p.get("pdf_url"),
                )
                add_edge(hub_id, nid, "query_match", "SCDF Fire Code", 1.2)

        for t1, n1 in list(scdf_title_to_nid.items()):
            for nbr in self.scdf_neighbors.get(t1, []):
                t2 = nbr["title"]
                if t2 in scdf_title_to_nid:
                    add_edge(n1, scdf_title_to_nid[t2], "code_rel", "SCDF Graph Link", 1.8)

        # 7. CORENET X IFC+SG BIM Components & Code-to-BIM Links
        comp_by_ifc_token = defaultdict(list)
        comp_nodes = []
        for idx, comp in enumerate(top_components[:6]):
            cname = comp["component"]
            ifc_str = ", ".join(comp["ifc_entities"][:2]) or "IFC4 Element"
            pset_str = ", ".join(comp["property_sets"][:4]) or "Native IFC Attributes"
            desc = (
                f"CORENET X BIM Component: {cname}\n"
                f"IFC4 Entities: {', '.join(comp['ifc_entities']) or 'Standard'}\n"
                f"SubTypes: {', '.join(comp['subtypes'][:6]) or 'Standard'}\n"
                f"Property Sets: {pset_str}\n"
                f"Agencies: {', '.join(comp['agencies'])} ({comp['param_count']} parameters)"
            )
            nid = add_node(
                f"ifc:{cname}",
                label=cname,
                full_title=f"{cname} ({ifc_str})",
                group="IFCSG",
                agency_label="CORENET X BIM Specs",
                ntype="BIM_COMPONENT",
                weight=6.4 - idx * 0.2,
                description=desc,
                meta={
                    "ifc_entities": comp["ifc_entities"],
                    "property_sets": comp["property_sets"],
                    "agencies": comp["agencies"],
                    "revit": comp["revit"],
                    "archicad": comp["archicad"],
                    "param_count": comp["param_count"],
                },
            )
            comp_nodes.append((nid, comp))
            comp_by_ifc_token[cname.casefold()].append(nid)
            for cls in comp["ifc_entities"]:
                comp_by_ifc_token[cls.casefold()].append(nid)
            for ps in comp["property_sets"]:
                comp_by_ifc_token[ps.casefold()].append(nid)

        # Connect Bridge Checks -> IFC+SG Components
        for chk_nid, chk in chk_ids:
            cls_low = str(chk.get("ifc_class", "")).casefold()
            for target_ifc_nid in comp_by_ifc_token.get(cls_low, []):
                add_edge(chk_nid, target_ifc_nid, "bim_link", f"Maps to {chk['ifc_class']}", 2.4)

        # Connect BCA & SCDF Clauses -> IFC+SG Components via AI Vector Matches
        for bca_t, bca_nid in bca_title_to_nid.items():
            for ifc_title, vscore in self.bca_to_ifc_links.get(bca_t, []):
                for target_ifc_nid in comp_by_ifc_token.get(ifc_title.casefold(), []):
                    add_edge(bca_nid, target_ifc_nid, "bim_link", f"AI BIM Match ({vscore:.2f})", 2.2)

        for scdf_t, scdf_nid in scdf_title_to_nid.items():
            for ifc_title, vscore in self.scdf_to_ifc_links.get(scdf_t, []):
                for target_ifc_nid in comp_by_ifc_token.get(ifc_title.casefold(), []):
                    add_edge(scdf_nid, target_ifc_nid, "bim_link", f"AI BIM Match ({vscore:.2f})", 2.2)

        # Ensure every IFC+SG component connects to relevant code clauses or hub
        code_candidates = (
            list(bca_title_to_nid.values())
            + list(ad_title_to_nid.values())
            + list(lta_title_to_nid.values())
            + list(scdf_title_to_nid.values())
        )
        for ifc_nid, comp in comp_nodes:
            has_bim_edge = any(e["source"] == ifc_nid or e["target"] == ifc_nid for e in edges.values())
            kw_tokens = [
                w.casefold()
                for w in re.split(r"[\s/_()-]+", comp["component"])
                if len(w) >= 4
            ]
            if kw_tokens and code_candidates:
                matched_clauses = 0
                for cnid in code_candidates:
                    cblob = f"{nodes[cnid]['full_title']} {nodes[cnid]['description'][:260]}".casefold()
                    if any(k in cblob for k in kw_tokens):
                        add_edge(cnid, ifc_nid, "bim_link", "BIM Element Mapping", 1.9)
                        matched_clauses += 1
                        if matched_clauses >= 2:
                            break
            if not has_bim_edge and not any(e["source"] == ifc_nid or e["target"] == ifc_nid for e in edges.values()):
                add_edge(hub_id, ifc_nid, "bim_link", "CORENET X Spec", 1.3)

        return {
            "nodes": list(nodes.values()),
            "edges": list(edges.values()),
        }

    def search(self, query, agency_filter="ALL"):
        raw_terms, expanded_terms = expand_terms(query)
        if not expanded_terms:
            return {
                "query": query,
                "expanded_terms": [],
                "stats": self.stats,
                "graph": {"nodes": [], "edges": []},
            }

        # 1. Verified Bridge Checks (05_ifcsg/bridge.json)
        entity_by_id = {e["id"]: e for e in self.bridge["ifc_entities"]}
        bridge_checks = []
        for chk in self.bridge["checks"]:
            ent = entity_by_id[chk["ifc_entity_id"]]
            blob = " ".join([
                chk["topic"], chk["title"], chk["code_ref"], chk["applies_when"],
                chk["measurement_basis"], ent["ifc_class"], ent["predefined_type"], ent["label"],
                " ".join(ent["graphrag_full_entities"]),
            ])
            sc = self._score_blob(blob, raw_terms, expanded_terms)
            if sc > 0:
                bridge_checks.append({
                    **chk,
                    "score": sc,
                    "ifc_class": ent["ifc_class"],
                    "predefined_type": ent["predefined_type"],
                    "pdf_url": f"{BCA_PDF_URL}#page={chk['pdf_page']}" if chk.get("pdf_page") else None,
                })
        bridge_checks.sort(key=lambda x: (-x["score"], x["check_id"]))

        # 2. Multi-code cross-agency clauses (BCA + SCDF + Approved Doc)
        multicode_hits = []
        for row in self.mc_records.values():
            blob = f"{row['title']} {row['authority']} {row['code_ref']} {row['applies_when']} {row['text']}"
            sc = self._score_blob(blob, raw_terms, expanded_terms)
            if sc > 0:
                multicode_hits.append({
                    "id": row["id"],
                    "authority": row["authority"],
                    "edition": row["edition"],
                    "code_ref": row["code_ref"],
                    "source_locator": row["source_locator"],
                    "applies_when": row["applies_when"],
                    "text": row["text"],
                    "source_url": row["source_url"],
                    "score": sc,
                })
        multicode_hits.sort(key=lambda x: (-x["score"], x["authority"], x["code_ref"]))

        # 3. BCA 116-page entities (Clauses, Spaces, Measurements, Elements, Components)
        bca_scored = []
        matched_bca_titles = set()
        for r in self.bca_entities.itertuples(index=False):
            title = str(r.title)
            desc = clean_entity_desc(r.description)
            sc = self._score_blob(f"{title} {title} {desc}", raw_terms, expanded_terms)
            if sc > 0:
                pages = self._pages_for_entity(r.text_unit_ids)
                bca_scored.append({
                    "title": title,
                    "type": str(r.type),
                    "degree": int(r.degree),
                    "description": desc,
                    "pages": pages,
                    "pdf_url": f"{BCA_PDF_URL}#page={pages[0]}" if pages else None,
                    "score": round(sc + min(int(r.degree), 30) * 0.08, 2),
                })
        bca_scored.sort(key=lambda x: (-x["score"], -x["degree"], x["title"]))
        matched_bca_titles = {x["title"] for x in bca_scored[:25]}

        bca_clauses = [x for x in bca_scored if x["type"] in {"CLAUSE", "TABLE", "FIGURE"}][:18]
        bca_measurements = [x for x in bca_scored if x["type"] in {"MEASUREMENT", "CONDITION"}][:18]
        bca_objects = [x for x in bca_scored if x["type"] in {"SPACE", "BUILDING ELEMENT", "COMPONENT", "SYSTEM", "BUILDING USE"}][:18]

        # Pull measurements/clauses directly connected in the BCA graph to top matched objects
        for item in bca_clauses[:12]:
            nbrs = self.bca_neighbors.get(item["title"], [])
            item["related_measurements"] = [n["title"] for n in nbrs if n["type"] == "MEASUREMENT"][:6]
            item["related_objects"] = [n["title"] for n in nbrs if n["type"] in {"SPACE", "COMPONENT", "BUILDING ELEMENT", "SYSTEM"}][:5]

        # 4. BCA Source PDF Page excerpts
        page_hits = []
        for r in self.bca_docs.itertuples(index=False):
            text = str(r.text or "")
            sc = self._score_blob(text, raw_terms, expanded_terms)
            if sc > 0:
                m = re.search(r"p\.\s*(\d+)", str(r.title))
                page_no = int(m.group(1)) if m else None
                low = text.casefold()
                pos = next((low.find(t) for t in raw_terms + expanded_terms if low.find(t) >= 0), 0)
                start = max(0, pos - 140)
                snippet = ("..." if start > 0 else "") + text[start:start + 520].strip() + ("..." if start + 520 < len(text) else "")
                page_hits.append({
                    "title": str(r.title),
                    "page": page_no,
                    "pdf_url": f"{BCA_PDF_URL}#page={page_no}" if page_no else None,
                    "score": sc,
                    "snippet": snippet,
                })
        page_hits.sort(key=lambda x: (-x["score"], x["page"] or 999))

        # 4b. SCDF Fire Code 2023 (540-page PDF) hits
        scdf_hits = []
        for row in self.scdf_pages:
            text = str(row.get("text") or "")
            sc = self._score_blob(f"{row.get('chapter','')} {row.get('code_ref','')} {text}", raw_terms, expanded_terms)
            if sc > 0:
                low = text.casefold()
                pos = next((low.find(t) for t in raw_terms + expanded_terms if low.find(t) >= 0), 0)
                start = max(0, pos - 140)
                snippet = ("..." if start > 0 else "") + text[start:start + 520].strip() + ("..." if start + 520 < len(text) else "")
                scdf_hits.append({
                    "title": row.get("title", ""),
                    "chapter": row.get("chapter", ""),
                    "code_ref": row.get("code_ref", ""),
                    "page": int(row["pdf_page"]) if str(row.get("pdf_page", "")).isdigit() else None,
                    "pdf_url": row.get("source_url"),
                    "score": sc,
                    "snippet": snippet,
                })
        scdf_hits.sort(key=lambda x: (-x["score"], x["page"] or 999))

        # 4c. SCDF 540-page GraphRAG extracted clauses & dimensions
        scdf_clauses = []
        matched_scdf_titles = set()
        if not self.scdf_entities.empty:
            scdf_scored = []
            for r in self.scdf_entities.itertuples(index=False):
                title = str(r.title)
                desc = clean_entity_desc(r.description)
                sc = self._score_blob(f"{title} {title} {desc}", raw_terms, expanded_terms)
                if sc > 0:
                    pages = sorted({
                        self.scdf_unit_page[str(uid)]
                        for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                        if str(uid) in self.scdf_unit_page and self.scdf_unit_page[str(uid)] is not None
                    })
                    scdf_scored.append({
                        "title": title,
                        "type": str(r.type),
                        "degree": int(r.degree),
                        "description": desc,
                        "pages": pages,
                        "pdf_url": f"{SCDF_PDF_URL}#page={pages[0]}" if pages else None,
                        "score": round(sc + min(int(r.degree), 30) * 0.08, 2),
                    })
            scdf_scored.sort(key=lambda x: (-x["score"], -x["degree"], x["title"]))
            matched_scdf_titles = {x["title"] for x in scdf_scored[:25]}
            scdf_clauses = [x for x in scdf_scored if x["type"] in {"CLAUSE", "TABLE", "FIGURE", "MEASUREMENT"}][:20]
            for item in scdf_clauses[:15]:
                nbrs = self.scdf_neighbors.get(item["title"], [])
                item["related_measurements"] = [n["title"] for n in nbrs if n["type"] == "MEASUREMENT"][:6]
                item["related_objects"] = [n["title"] for n in nbrs if n["type"] in {"SPACE", "COMPONENT", "BUILDING ELEMENT", "SYSTEM"}][:5]

        # 4d. BCA Approved Document V7.08 (Colab GPU GraphRAG)
        ad_clauses = []
        if not self.ad_entities.empty:
            for r in self.ad_entities.itertuples(index=False):
                title, desc, etype = str(r.title), clean_entity_desc(r.description), str(r.type)
                if etype not in {"CLAUSE", "TABLE", "SECTION", "STANDARD"}:
                    continue
                sc = self._score_blob(f"{title} {title} {desc}", raw_terms, expanded_terms)
                if sc > 0:
                    pages = sorted({
                        self.ad_unit_page[str(uid)]
                        for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                        if str(uid) in self.ad_unit_page and self.ad_unit_page[str(uid)] is not None
                    })
                    gpu_links = [
                        n["title"] for n in self.ad_neighbors.get(title, [])
                        if "gpu_semantic" in n["desc"] or n["title"].startswith("STANDARD:")
                    ][:5]
                    ad_clauses.append({
                        "title": title,
                        "type": etype,
                        "degree": int(r.degree),
                        "description": desc,
                        "pages": pages,
                        "pdf_url": f"{AD_PDF_URL}#page={pages[0]}" if pages else None,
                        "gpu_links": gpu_links,
                        "score": round(sc + min(int(r.degree), 20) * 0.08, 2),
                    })
            ad_clauses.sort(key=lambda x: (-x["score"], -x["degree"], x["title"]))
            ad_clauses = ad_clauses[:20]

        # 4e. LTA Vehicle Parking Provision Code (Colab GPU GraphRAG + Cross-Agency BCA AD Links)
        lta_clauses = []
        if not self.lta_entities.empty:
            for r in self.lta_entities.itertuples(index=False):
                title, desc, etype = str(r.title), clean_entity_desc(r.description), str(r.type)
                if etype not in {"CLAUSE", "TABLE", "DIAGRAM", "CHAPTER"}:
                    continue
                sc = self._score_blob(f"{title} {title} {desc}", raw_terms, expanded_terms)
                if sc > 0:
                    pages = sorted({
                        self.lta_unit_page[str(uid)]
                        for uid in (r.text_unit_ids if r.text_unit_ids is not None else [])
                        if str(uid) in self.lta_unit_page and self.lta_unit_page[str(uid)] is not None
                    })
                    raw_cross = self.lta_ad_map.get(title, [])[:3]
                    cross_ad = [f"{m['ad_entity']} ({m['score']:.3f})" for m in raw_cross]
                    cross_ad_items = []
                    for m in raw_cross:
                        ad_rec = self.ad_by_title.get(m["ad_entity"])
                        cross_ad_items.append({
                            "title": m["ad_entity"],
                            "score": round(m["score"], 3),
                            "pages": ad_rec["pages"] if ad_rec else [],
                            "pdf_url": ad_rec["pdf_url"] if ad_rec else None,
                        })
                    lta_clauses.append({
                        "title": title,
                        "type": etype,
                        "degree": int(r.degree),
                        "description": desc,
                        "pages": pages,
                        "pdf_url": f"{LTA_PDF_URL}#page={pages[0]}" if pages else None,
                        "cross_ad": cross_ad,
                        "cross_ad_items": cross_ad_items,
                        "score": round(sc + min(int(r.degree), 20) * 0.08, 2),
                    })
            lta_clauses.sort(key=lambda x: (-x["score"], -x["degree"], x["title"]))
            lta_clauses = lta_clauses[:20]

        # 5. IFC+SG Matched Components (direct text + pre-computed gemini-embedding-2 BCA->IFCSG matches)
        vector_boost = defaultdict(float)
        if not self.auto_matches.empty and matched_bca_titles:
            col = "code_entity" if "code_entity" in self.auto_matches.columns else "bca_entity"
            sub = self.auto_matches[
                (self.auto_matches[col].isin(matched_bca_titles))
                & (self.auto_matches["cosine_score"] >= 0.70)
                & (self.auto_matches["rank"] == 1)
            ]
            for r in sub.itertuples(index=False):
                vector_boost[str(r.ifcsg_title)] = max(vector_boost[str(r.ifcsg_title)], float(r.cosine_score))
        if not self.scdf_matches.empty and matched_scdf_titles:
            sub_s = self.scdf_matches[
                (self.scdf_matches["code_entity"].isin(matched_scdf_titles))
                & (self.scdf_matches["cosine_score"] >= 0.72)
                & (self.scdf_matches["rank"] == 1)
            ]
            for r in sub_s.itertuples(index=False):
                vector_boost[str(r.ifcsg_title)] = max(vector_boost[str(r.ifcsg_title)], float(r.cosine_score))

        comp_rows = []
        for comp, grp in self.ifc_params.groupby("component"):
            if not comp:
                continue
            agencies = sorted({a for a in grp["agency"] if a})
            if agency_filter != "ALL" and agency_filter not in agencies and "All" not in agencies:
                continue
            ifc_classes = sorted({c for c in grp["ifc_entity"] if c and c.upper() != "N.A"})
            subtypes = sorted({
                s.strip() for raw in grp["ifc_subtypes"] if raw and raw.upper() != "N.A"
                for s in raw.split(",") if s.strip()
            })
            psets = sorted({p for p in grp["property_set"] if p})
            prop_names = sorted({p for p in grp["property_name"] if p})
            blob = " ".join([
                comp, " ".join(ifc_classes), " ".join(subtypes),
                " ".join(psets), " ".join(prop_names),
                " ".join(grp["parameter"].astype(str).tolist()),
            ])
            text_score = self._score_blob(blob, raw_terms, expanded_terms)
            vec_score = max(
                [vector_boost.get(comp, 0.0)]
                + [vector_boost.get(c, 0.0) for c in ifc_classes]
                + [vector_boost.get(p, 0.0) for p in psets]
            )
            total_score = text_score + (vec_score * 5.0 if vec_score > 0 else 0.0)
            if total_score > 0:
                comp_rows.append({
                    "component": comp,
                    "agencies": agencies,
                    "disciplines": sorted({d for d in grp["discipline"] if d}),
                    "ifc_entities": ifc_classes,
                    "subtypes": subtypes,
                    "property_sets": psets,
                    "revit": sorted({x for x in grp["revit"] if x and x.upper() != "N.A"}),
                    "archicad": sorted({x for x in grp["archicad"] if x and x.upper() != "N.A"}),
                    "tekla": sorted({x for x in grp["tekla"] if x and x.upper() != "N.A"}),
                    "bentley": sorted({x for x in grp["bentley"] if x and x.upper() != "N.A"}),
                    "param_count": len(grp),
                    "vector_match": round(vec_score, 3) if vec_score > 0 else None,
                    "score": round(total_score, 2),
                })
        comp_rows.sort(key=lambda x: (-x["score"], x["component"]))
        top_components = comp_rows[:14]
        selected_comp_names = {c["component"] for c in top_components[:10]}

        # 6. Exact CORENET X Parameter Table for matched components (plus direct parameter hits)
        param_rows = []
        for r in self.ifc_params.itertuples(index=False):
            if r.is_subtype_declaration:
                continue
            if agency_filter != "ALL" and r.agency not in (agency_filter, "All"):
                continue
            in_comp = r.component in selected_comp_names
            blob = f"{r.component} {r.parameter} {r.ifc_entity} {r.ifc_subtypes} {r.property_set} {r.property_name} {r.accepted_values}"
            sc = self._score_blob(blob, raw_terms, expanded_terms)
            if in_comp or sc >= 3.0:
                param_rows.append({
                    "agency": r.agency,
                    "discipline": r.discipline,
                    "component": r.component,
                    "parameter": r.parameter,
                    "ifc_entity": r.ifc_entity,
                    "ifc_subtypes": r.ifc_subtypes,
                    "property_set": r.property_set,
                    "property_name": r.property_name,
                    "property_type": r.property_type,
                    "property_unit": r.property_unit,
                    "accepted_values": r.accepted_values,
                    "sample_value": r.sample_value,
                    "score": sc + (2.0 if in_comp else 0.0),
                })
        param_rows.sort(key=lambda x: (-x["score"], x["component"], x["agency"], x["property_set"], x["property_name"]))

        # 7. Controlled Space Values matching query
        sv_hits = []
        for r in self.ifc_space_values.itertuples(index=False):
            sc = self._score_blob(f"{r.property} {r.value} {r.development_use}", raw_terms, expanded_terms)
            if sc > 0:
                sv_hits.append({
                    "property": r.property,
                    "value": r.value,
                    "development_use": r.development_use,
                    "score": sc,
                })
        sv_hits.sort(key=lambda x: (-x["score"], x["property"], x["value"]))

        # 8. Build Interactive Multi-Code + IFC+SG Knowledge Graph
        graph = self._build_search_graph(
            query=query,
            bridge_checks=bridge_checks,
            multicode_hits=multicode_hits,
            bca_clauses=bca_clauses,
            bca_measurements=bca_measurements,
            bca_objects=bca_objects,
            ad_clauses=ad_clauses,
            lta_clauses=lta_clauses,
            scdf_clauses=scdf_clauses,
            scdf_hits=scdf_hits,
            top_components=top_components,
        )

        return {
            "query": query,
            "agency_filter": agency_filter,
            "expanded_terms": expanded_terms,
            "stats": self.stats,
            "design": {
                "bridge_checks": bridge_checks,
                "multicode_clauses": multicode_hits[:12],
                "bca_clauses": bca_clauses,
                "bca_measurements": bca_measurements,
                "bca_objects": bca_objects,
                "pdf_pages": page_hits[:12],
                "scdf_clauses": scdf_clauses,
                "scdf_pages": scdf_hits[:18],
                "ad_clauses": ad_clauses,
                "lta_clauses": lta_clauses,
            },
            "ifcsg": {
                "components": top_components,
                "parameters": param_rows[:120],
                "space_values": sv_hits[:60],
            },
            "graph": graph,
        }


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="light">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Singapore BIM Compliance Studio — BCA · LTA · SCDF · CORENET X</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=Fraunces:opsz,wght@9..144,600;9..144,700&family=JetBrains+Mono:wght@400;500;600&family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" rel="stylesheet" />
<style>
  /* ==========================================================================
     SINGAPORE ARCHITECTURAL STUDIO — THEME TOKENS
     Light Studio (default warm drafting paper) + Dark Blueprint Mode (#0B111E)
     ========================================================================== */
  :root,
  [data-theme="light"] {
    --bg: #F8F7F4;
    --bg-subtle: #F1EFEA;
    --surface: #FFFFFF;
    --surface-hover: #FAF9F6;
    --surface-inset: #F3F1EC;
    --ink: #141821;
    --ink-secondary: #434C5E;
    --ink-muted: #6E7787;
    --border: #E4E1DA;
    --border-strong: #CCC7BC;
    --grid-line: rgba(20, 24, 33, 0.038);
    --shadow-sm: 0 1px 2px rgba(20, 24, 33, 0.04), 0 2px 6px rgba(20, 24, 33, 0.03);
    --shadow-md: 0 6px 20px rgba(20, 24, 33, 0.07), 0 1px 3px rgba(20, 24, 33, 0.04);
    --shadow-drawer: -12px 0 40px rgba(20, 24, 33, 0.14);

    /* Obsidian-Matched Semantic Agency Colors (Light Studio) */
    --sky-ink: #0369A1;
    --sky-bg: #E0F2FE;
    --sky-border: #7DD3FC;
    --sky-dot: #0284C7;

    --emerald-ink: #047857;
    --emerald-bg: #D1FAE5;
    --emerald-border: #6EE7B7;
    --emerald-dot: #059669;

    --violet-ink: #6D28D9;
    --violet-bg: #EDE9FE;
    --violet-border: #C4B5FD;
    --violet-dot: #7C3AED;

    --coral-ink: #BE123C;
    --coral-bg: #FFE4E6;
    --coral-border: #FDA4AF;
    --coral-dot: #E11D48;

    --amber-ink: #B45309;
    --amber-bg: #FEF3C7;
    --amber-border: #FCD34D;
    --amber-dot: #D97706;

    --dim-bg: #FEF3C7;
    --dim-ink: #92400E;
    --dim-border: #FDE68A;

    --accent: #0F4C81;
    --accent-hover: #0B3B66;
    --accent-ink: #FFFFFF;
    --canvas-bg: #FBFBF9;
    --canvas-grid: rgba(20, 24, 33, 0.055);
    --label-bg: rgba(255, 255, 255, 0.92);
  }

  [data-theme="dark"] {
    --bg: #0B111E;
    --bg-subtle: #0F1729;
    --surface: #131D31;
    --surface-hover: #18243D;
    --surface-inset: #0D1525;
    --ink: #F1F5F9;
    --ink-secondary: #CBD5E1;
    --ink-muted: #8B9BB4;
    --border: #23324E;
    --border-strong: #34496E;
    --grid-line: rgba(56, 189, 248, 0.055);
    --shadow-sm: 0 2px 8px rgba(0, 0, 0, 0.28);
    --shadow-md: 0 8px 26px rgba(0, 0, 0, 0.42);
    --shadow-drawer: -12px 0 44px rgba(0, 0, 0, 0.65);

    /* Obsidian-Matched Semantic Agency Colors (Dark Blueprint) */
    --sky-ink: #7DD3FC;
    --sky-bg: rgba(56, 189, 248, 0.14);
    --sky-border: rgba(56, 189, 248, 0.38);
    --sky-dot: #38BDF8;

    --emerald-ink: #6EE7B7;
    --emerald-bg: rgba(52, 211, 153, 0.14);
    --emerald-border: rgba(52, 211, 153, 0.38);
    --emerald-dot: #34D399;

    --violet-ink: #DDD6FE;
    --violet-bg: rgba(167, 139, 250, 0.16);
    --violet-border: rgba(167, 139, 250, 0.42);
    --violet-dot: #A78BFA;

    --coral-ink: #FDA4AF;
    --coral-bg: rgba(251, 113, 133, 0.15);
    --coral-border: rgba(251, 113, 133, 0.42);
    --coral-dot: #FB7185;

    --amber-ink: #FDE68A;
    --amber-bg: rgba(251, 191, 36, 0.15);
    --amber-border: rgba(251, 191, 36, 0.42);
    --amber-dot: #FBBF24;

    --dim-bg: rgba(251, 191, 36, 0.18);
    --dim-ink: #FDE68A;
    --dim-border: rgba(251, 191, 36, 0.36);

    --accent: #38BDF8;
    --accent-hover: #7DD3FC;
    --accent-ink: #07101E;
    --canvas-bg: #090E1A;
    --canvas-grid: rgba(56, 189, 248, 0.065);
    --label-bg: rgba(15, 23, 41, 0.90);
  }

  * { box-sizing: border-box; }
  html, body {
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--ink);
    font-family: "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    font-size: 14.5px;
    line-height: 1.58;
    -webkit-font-smoothing: antialiased;
    transition: background-color 0.2s ease, color 0.2s ease;
  }

  /* Architectural Drafting Grid Header */
  .studio-header {
    background-color: var(--surface);
    background-image:
      linear-gradient(to right, var(--grid-line) 1px, transparent 1px),
      linear-gradient(to bottom, var(--grid-line) 1px, transparent 1px);
    background-size: 24px 24px;
    border-bottom: 1px solid var(--border);
    padding: 18px 28px 0;
  }
  .header-inner {
    max-width: 1440px;
    margin: 0 auto;
  }
  .masthead {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    margin-bottom: 18px;
  }
  .brand {
    display: flex;
    align-items: center;
    gap: 13px;
  }
  .brand-mark {
    width: 40px;
    height: 40px;
    border-radius: 10px;
    background: var(--accent);
    color: var(--accent-ink);
    display: grid;
    place-items: center;
    box-shadow: var(--shadow-sm);
    flex-shrink: 0;
  }
  .brand-title {
    margin: 0;
    font-family: "Fraunces", Georgia, serif;
    font-size: 21px;
    font-weight: 700;
    letter-spacing: -0.02em;
    line-height: 1.15;
  }
  .brand-sub {
    font-size: 12.5px;
    color: var(--ink-muted);
    margin-top: 2px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
  }
  .header-actions {
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
  }

  /* Subtle In-Progress Indexer Pill (hidden when complete / not_started) */
  .indexer-pill {
    display: none;
    align-items: center;
    gap: 7px;
    padding: 5px 11px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 600;
    background: var(--emerald-bg);
    color: var(--emerald-ink);
    border: 1px solid var(--emerald-border);
  }
  .pulse-dot {
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--emerald-dot);
    animation: pulseAnim 1.4s infinite ease-in-out;
  }
  @keyframes pulseAnim {
    0%, 100% { opacity: 1; transform: scale(1); }
    50% { opacity: 0.4; transform: scale(0.8); }
  }

  .btn {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 8px 14px;
    font-family: inherit;
    font-size: 13px;
    font-weight: 600;
    border-radius: 9px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink);
    cursor: pointer;
    transition: all 0.15s ease;
    text-decoration: none;
    white-space: nowrap;
  }
  .btn:hover {
    border-color: var(--border-strong);
    background: var(--surface-hover);
    transform: translateY(-1px);
  }
  .btn-primary {
    background: var(--accent);
    color: var(--accent-ink);
    border-color: transparent;
    padding: 11px 22px;
    font-size: 14px;
  }
  .btn-primary:hover {
    background: var(--accent-hover);
    border-color: transparent;
    color: var(--accent-ink);
  }
  .btn-sm {
    padding: 5px 11px;
    font-size: 12px;
    border-radius: 7px;
  }

  /* Hero Search Box */
  .hero-search-wrap {
    display: flex;
    gap: 10px;
    align-items: stretch;
    max-width: 1060px;
  }
  .search-input-box {
    flex: 1;
    position: relative;
    display: flex;
    align-items: center;
  }
  .search-icon {
    position: absolute;
    left: 15px;
    color: var(--ink-muted);
    pointer-events: none;
  }
  .search-input-box input {
    width: 100%;
    padding: 13px 74px 13px 44px;
    font-family: inherit;
    font-size: 15.5px;
    font-weight: 500;
    color: var(--ink);
    background: var(--bg);
    border: 1.5px solid var(--border-strong);
    border-radius: 11px;
    outline: none;
    box-shadow: var(--shadow-sm);
    transition: border-color 0.15s ease, box-shadow 0.15s ease, background 0.15s ease;
  }
  .search-input-box input:focus {
    background: var(--surface);
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.18);
  }
  .search-kbd {
    position: absolute;
    right: 12px;
    display: flex;
    align-items: center;
    gap: 6px;
  }
  .kbd-hint {
    font-family: "JetBrains Mono", monospace;
    font-size: 11px;
    color: var(--ink-muted);
    border: 1px solid var(--border);
    background: var(--surface);
    padding: 2px 6px;
    border-radius: 5px;
  }
  .clear-btn {
    border: none;
    background: transparent;
    color: var(--ink-muted);
    font-size: 17px;
    cursor: pointer;
    padding: 2px 5px;
    line-height: 1;
  }
  .clear-btn:hover { color: var(--ink); }

  /* Guided Real-World Design Scenario Cards */
  .scenarios-section {
    margin-top: 15px;
  }
  .scenarios-label {
    font-size: 11.5px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--ink-muted);
    margin-bottom: 8px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .scenario-grid {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 10px;
  }
  @media (max-width: 1150px) {
    .scenario-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  }
  @media (max-width: 720px) {
    .scenario-grid { grid-template-columns: 1fr 1fr; }
    .hero-search-wrap { flex-direction: column; }
  }
  .scenario-card {
    text-align: left;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 10px 12px;
    cursor: pointer;
    transition: all 0.16s ease;
    display: flex;
    align-items: flex-start;
    gap: 10px;
    font-family: inherit;
    color: var(--ink);
  }
  .scenario-card:hover {
    background: var(--surface);
    border-color: var(--accent);
    box-shadow: var(--shadow-sm);
    transform: translateY(-1px);
  }
  .scenario-card.active {
    background: var(--surface);
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(15, 76, 129, 0.15);
  }
  [data-theme="dark"] .scenario-card.active {
    box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.25);
  }
  .scenario-emoji {
    font-size: 19px;
    line-height: 1.1;
    margin-top: 1px;
    flex-shrink: 0;
  }
  .scenario-title {
    font-size: 12.8px;
    font-weight: 700;
    line-height: 1.25;
    margin-bottom: 2px;
  }
  .scenario-desc {
    font-size: 11.3px;
    color: var(--ink-muted);
    line-height: 1.3;
  }

  /* Agency Filter Pills + Workspace Mode Switcher */
  .filter-and-modes {
    margin-top: 16px;
    display: flex;
    flex-wrap: wrap;
    align-items: flex-end;
    justify-content: space-between;
    gap: 14px;
  }
  .mode-tabs {
    display: flex;
    gap: 4px;
    flex-wrap: wrap;
  }
  .mode-tab {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 11px 16px;
    font-family: inherit;
    font-size: 13.5px;
    font-weight: 700;
    color: var(--ink-secondary);
    background: transparent;
    border: 1px solid transparent;
    border-bottom: 3px solid transparent;
    border-radius: 9px 9px 0 0;
    cursor: pointer;
    transition: all 0.15s ease;
  }
  .mode-tab:hover {
    color: var(--ink);
    background: var(--bg-subtle);
  }
  .mode-tab.active {
    color: var(--ink);
    background: var(--bg);
    border-color: var(--border);
    border-bottom-color: var(--accent);
  }
  .count-pill {
    font-family: "JetBrains Mono", monospace;
    font-size: 11.5px;
    font-weight: 600;
    padding: 1px 7px;
    border-radius: 999px;
    background: var(--surface-inset);
    color: var(--ink-secondary);
    border: 1px solid var(--border);
  }
  .mode-tab.active .count-pill {
    background: var(--accent);
    color: var(--accent-ink);
    border-color: transparent;
  }

  .agency-pill-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 6px;
    padding-bottom: 10px;
  }
  .agency-filter-pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 999px;
    font-family: inherit;
    font-size: 12px;
    font-weight: 600;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--ink-secondary);
    cursor: pointer;
    transition: all 0.14s ease;
  }
  .agency-filter-pill:hover {
    border-color: var(--border-strong);
    color: var(--ink);
  }
  .agency-filter-pill.active {
    background: var(--ink);
    color: var(--surface);
    border-color: var(--ink);
  }
  .agency-dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    flex-shrink: 0;
  }
  .dot-sky { background: var(--sky-dot); }
  .dot-emerald { background: var(--emerald-dot); }
  .dot-violet { background: var(--violet-dot); }
  .dot-coral { background: var(--coral-dot); }
  .dot-amber { background: var(--amber-dot); }

  /* Workspace Main Container */
  .workspace {
    max-width: 1440px;
    margin: 0 auto;
    padding: 22px 28px 64px;
  }
  .mode-panel { display: none; }
  .mode-panel.active {
    display: block;
    animation: fadeSlide 0.18s ease-out;
  }
  @keyframes fadeSlide {
    from { opacity: 0; transform: translateY(4px); }
    to { opacity: 1; transform: translateY(0); }
  }

  /* ==========================================================================
     MODE 1: AT-A-GLANCE AGENCY COVERAGE BAR & REQUIREMENT CARDS
     ========================================================================== */
  .coverage-strip {
    display: grid;
    grid-template-columns: repeat(5, minmax(0, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }
  @media (max-width: 1050px) {
    .coverage-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  }
  .cov-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 11px;
    padding: 12px 14px;
    cursor: pointer;
    text-align: left;
    font-family: inherit;
    color: var(--ink);
    box-shadow: var(--shadow-sm);
    transition: all 0.15s ease;
    position: relative;
    overflow: hidden;
  }
  .cov-card::before {
    content: "";
    position: absolute;
    left: 0;
    top: 0;
    bottom: 0;
    width: 4px;
    background: var(--border-strong);
  }
  .cov-card.ag-BCA_COA::before { background: var(--sky-dot); }
  .cov-card.ag-BCA_AD::before { background: var(--emerald-dot); }
  .cov-card.ag-LTA::before { background: var(--violet-dot); }
  .cov-card.ag-SCDF::before { background: var(--coral-dot); }
  .cov-card.ag-ALL::before { background: var(--accent); }

  .cov-card:hover {
    transform: translateY(-1px);
    border-color: var(--border-strong);
  }
  .cov-card.active {
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(15, 76, 129, 0.16), var(--shadow-sm);
  }
  [data-theme="dark"] .cov-card.active {
    box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.28), var(--shadow-sm);
  }
  .cov-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    margin-bottom: 4px;
  }
  .cov-name {
    font-size: 12.5px;
    font-weight: 700;
    line-height: 1.25;
  }
  .cov-num {
    font-family: "JetBrains Mono", monospace;
    font-size: 16px;
    font-weight: 700;
  }
  .cov-sub {
    font-size: 11.5px;
    color: var(--ink-muted);
  }

  /* Sub-toolbar inside Mode 1 */
  .rules-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 16px;
  }
  .subfilter-group {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .subfilter-btn {
    padding: 6px 12px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 600;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--surface);
    color: var(--ink-secondary);
    cursor: pointer;
  }
  .subfilter-btn.active {
    background: var(--accent);
    color: var(--accent-ink);
    border-color: transparent;
  }
  .synonym-hint {
    font-size: 12px;
    color: var(--ink-muted);
  }

  /* Agency Section Headers */
  .agency-group-block {
    margin-bottom: 28px;
  }
  .agency-group-header {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 12px;
    padding-bottom: 8px;
    border-bottom: 1px solid var(--border);
  }
  .agency-group-title {
    margin: 0;
    font-family: "Fraunces", Georgia, serif;
    font-size: 17.5px;
    font-weight: 700;
    display: flex;
    align-items: center;
    gap: 9px;
  }

  /* Requirement Cards */
  .req-grid {
    display: grid;
    grid-template-columns: 1fr;
    gap: 12px;
  }
  .req-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-left-width: 4px;
    border-radius: 12px;
    padding: 16px 20px;
    box-shadow: var(--shadow-sm);
    transition: border-color 0.15s ease, box-shadow 0.15s ease;
  }
  .req-card:hover {
    box-shadow: var(--shadow-md);
  }
  .req-card.ag-BCA_COA { border-left-color: var(--sky-dot); }
  .req-card.ag-BCA_AD { border-left-color: var(--emerald-dot); }
  .req-card.ag-LTA { border-left-color: var(--violet-dot); }
  .req-card.ag-SCDF { border-left-color: var(--coral-dot); }
  .req-card.ag-IFCSG { border-left-color: var(--amber-dot); }

  .req-card-top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 8px;
  }
  .badge-row {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
  }
  .ag-badge {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 10px;
    border-radius: 999px;
    font-size: 11.5px;
    font-weight: 700;
    border: 1px solid transparent;
  }
  .ag-badge.sky { background: var(--sky-bg); color: var(--sky-ink); border-color: var(--sky-border); }
  .ag-badge.emerald { background: var(--emerald-bg); color: var(--emerald-ink); border-color: var(--emerald-border); }
  .ag-badge.violet { background: var(--violet-bg); color: var(--violet-ink); border-color: var(--violet-border); }
  .ag-badge.coral { background: var(--coral-bg); color: var(--coral-ink); border-color: var(--coral-border); }
  .ag-badge.amber { background: var(--amber-bg); color: var(--amber-ink); border-color: var(--amber-border); }
  .ag-badge.neutral { background: var(--surface-inset); color: var(--ink-secondary); border-color: var(--border); }

  .req-title {
    margin: 0 0 8px;
    font-size: 15.5px;
    font-weight: 700;
    color: var(--ink);
    line-height: 1.35;
  }

  /* Human-Readable Threshold Requirement Pills */
  .threshold-box {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
    margin: 10px 0;
    padding: 10px 12px;
    background: var(--surface-inset);
    border: 1px solid var(--border);
    border-radius: 9px;
  }
  .threshold-label {
    font-size: 11.5px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    color: var(--ink-muted);
    margin-right: 4px;
  }
  .req-pill {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 4px 10px;
    border-radius: 7px;
    font-family: "JetBrains Mono", monospace;
    font-size: 12px;
    font-weight: 600;
    background: var(--dim-bg);
    color: var(--dim-ink);
    border: 1px solid var(--dim-border);
  }
  .req-pill.bool-pill {
    font-family: "Plus Jakarta Sans", sans-serif;
    background: var(--emerald-bg);
    color: var(--emerald-ink);
    border-color: var(--emerald-border);
  }

  /* Highlighted Numeric Measurements */
  mark.dim-hl {
    font-family: "JetBrains Mono", monospace;
    font-size: 0.93em;
    font-weight: 600;
    background: var(--dim-bg);
    color: var(--dim-ink);
    border: 1px solid var(--dim-border);
    padding: 1px 5px;
    border-radius: 5px;
  }

  .clause-prose {
    color: var(--ink-secondary);
    font-size: 14px;
    line-height: 1.64;
    margin: 6px 0;
  }
  .clause-prose p {
    margin: 0 0 8px;
  }
  .clause-prose p:last-child { margin-bottom: 0; }

  .expand-toggle-btn {
    margin-top: 8px;
    background: none;
    border: none;
    padding: 0;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 700;
    color: var(--accent);
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }
  .expand-toggle-btn:hover { text-decoration: underline; }

  /* Auto-Rendered Markdown Tables inside Clauses */
  .md-table-wrap {
    margin: 10px 0;
    overflow-x: auto;
    border: 1px solid var(--border);
    border-radius: 9px;
    background: var(--bg);
  }
  table.md-table, table.studio-table {
    width: 100%;
    border-collapse: collapse;
    font-size: 12.8px;
  }
  table.md-table th, table.md-table td,
  table.studio-table th, table.studio-table td {
    text-align: left;
    padding: 9px 12px;
    border-bottom: 1px solid var(--border);
    vertical-align: top;
  }
  table.md-table th, table.studio-table th {
    background: var(--surface-inset);
    color: var(--ink);
    font-weight: 700;
    font-size: 12px;
    letter-spacing: 0.02em;
  }
  table.md-table tr:last-child td { border-bottom: none; }
  table.studio-table tr:hover td { background: var(--surface-hover); }

  /* Cross-Agency Link Chips */
  .cross-links-bar {
    margin-top: 11px;
    padding-top: 10px;
    border-top: 1px dashed var(--border);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 7px;
  }
  .cross-label {
    font-size: 12px;
    font-weight: 700;
    color: var(--ink-muted);
  }
  .cross-chip {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 999px;
    font-family: inherit;
    font-size: 12px;
    font-weight: 600;
    background: var(--emerald-bg);
    color: var(--emerald-ink);
    border: 1px solid var(--emerald-border);
    cursor: pointer;
    transition: transform 0.12s ease, filter 0.12s ease;
  }
  .cross-chip:hover {
    transform: translateY(-1px);
    filter: brightness(0.97);
  }
  .cross-chip.sky {
    background: var(--sky-bg);
    color: var(--sky-ink);
    border-color: var(--sky-border);
  }

  .pdf-link-btn {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 5px 11px;
    border-radius: 7px;
    font-size: 12px;
    font-weight: 700;
    background: var(--surface-inset);
    color: var(--ink);
    border: 1px solid var(--border);
    text-decoration: none;
    transition: all 0.14s ease;
  }
  .pdf-link-btn:hover {
    border-color: var(--accent);
    color: var(--accent);
    background: var(--surface);
  }

  /* ==========================================================================
     MODE 2: INTERACTIVE KNOWLEDGE GRAPH EXPLORER (HTML5 CANVAS + INSPECTOR)
     ========================================================================== */
  .graph-shell {
    display: grid;
    grid-template-columns: 1fr 390px;
    gap: 16px;
    min-height: 660px;
    align-items: start;
  }
  @media (max-width: 1060px) {
    .graph-shell { grid-template-columns: 1fr; }
  }
  .graph-stage-card {
    background: var(--canvas-bg);
    border: 1px solid var(--border);
    border-radius: 14px;
    position: relative;
    overflow: hidden;
    display: flex;
    flex-direction: column;
    height: 680px;
    box-shadow: var(--shadow-sm);
  }
  .graph-toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 11px 15px;
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    z-index: 3;
  }
  .graph-legend {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 10px;
    font-size: 12px;
    font-weight: 600;
    color: var(--ink-secondary);
  }
  .legend-item {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    cursor: pointer;
    padding: 3px 8px;
    border-radius: 999px;
    border: 1px solid transparent;
  }
  .legend-item:hover { background: var(--surface-inset); }
  .legend-item.muted-group { opacity: 0.38; }

  .graph-canvas-wrap {
    flex: 1;
    position: relative;
    min-height: 560px;
  }
  #kgCanvas {
    width: 100%;
    height: 100%;
    display: block;
    cursor: grab;
  }
  #kgCanvas:active { cursor: grabbing; }
  .graph-hint-bar {
    position: absolute;
    left: 14px;
    bottom: 12px;
    padding: 6px 11px;
    border-radius: 8px;
    font-size: 11.5px;
    color: var(--ink-muted);
    background: var(--label-bg);
    border: 1px solid var(--border);
    pointer-events: none;
  }

  .graph-inspector {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 18px 20px;
    box-shadow: var(--shadow-sm);
    max-height: 680px;
    overflow-y: auto;
  }
  .nbr-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    margin-top: 10px;
  }
  .nbr-btn {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    width: 100%;
    text-align: left;
    padding: 8px 11px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--ink);
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
    transition: all 0.13s ease;
  }
  .nbr-btn:hover {
    border-color: var(--accent);
    background: var(--surface-hover);
  }

  /* ==========================================================================
     MODE 3: BIM MODELER HANDOFF (CORENET X IFC+SG)
     ========================================================================== */
  .bim-header-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 13px;
    padding: 16px 20px;
    margin-bottom: 18px;
    box-shadow: var(--shadow-sm);
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
  }
  .tool-selector {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
  }
  .tool-tab {
    padding: 7px 13px;
    border-radius: 8px;
    font-family: inherit;
    font-size: 12.5px;
    font-weight: 700;
    border: 1px solid var(--border);
    background: var(--bg);
    color: var(--ink-secondary);
    cursor: pointer;
    transition: all 0.14s ease;
  }
  .tool-tab:hover { color: var(--ink); border-color: var(--border-strong); }
  .tool-tab.active {
    background: var(--amber-bg);
    color: var(--amber-ink);
    border-color: var(--amber-border);
  }

  .bim-comp-grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(340px, 1fr));
    gap: 14px;
    margin-bottom: 24px;
  }
  .bim-comp-card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-top: 3px solid var(--amber-dot);
    border-radius: 12px;
    padding: 15px 17px;
    box-shadow: var(--shadow-sm);
    display: flex;
    flex-direction: column;
    gap: 8px;
  }
  .bim-comp-card.selected-comp {
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(15, 76, 129, 0.18);
  }
  .mono-chip {
    font-family: "JetBrains Mono", monospace;
    font-size: 11.5px;
    padding: 2px 7px;
    border-radius: 5px;
    background: var(--surface-inset);
    color: var(--ink);
    border: 1px solid var(--border);
    display: inline-block;
  }
  .authoring-callout {
    margin-top: 4px;
    padding: 8px 11px;
    border-radius: 8px;
    background: var(--bg);
    border: 1px solid var(--border);
    font-size: 12px;
    color: var(--ink-secondary);
  }

  /* Slide-Over Clause Inspector Drawer (for Mode 1 Cross-Agency Clicks) */
  .drawer-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(11, 17, 30, 0.42);
    z-index: 90;
    display: none;
  }
  .drawer-backdrop.open { display: block; }
  .clause-drawer {
    position: fixed;
    top: 0;
    right: 0;
    bottom: 0;
    width: min(540px, 94vw);
    background: var(--surface);
    border-left: 1px solid var(--border);
    box-shadow: var(--shadow-drawer);
    z-index: 100;
    padding: 24px;
    overflow-y: auto;
    transform: translateX(102%);
    transition: transform 0.22s cubic-bezier(0.16, 1, 0.3, 1);
  }
  .clause-drawer.open { transform: translateX(0); }

  /* Toast Notification (No ugly browser alert!) */
  .studio-toast {
    position: fixed;
    bottom: 24px;
    right: 24px;
    background: var(--ink);
    color: var(--surface);
    padding: 12px 18px;
    border-radius: 10px;
    font-size: 13px;
    font-weight: 600;
    box-shadow: var(--shadow-md);
    z-index: 120;
    opacity: 0;
    transform: translateY(12px);
    pointer-events: none;
    transition: all 0.2s ease;
  }
  .studio-toast.show {
    opacity: 1;
    transform: translateY(0);
  }

  .empty-state {
    background: var(--surface);
    border: 1px dashed var(--border-strong);
    border-radius: 12px;
    padding: 32px 24px;
    text-align: center;
    color: var(--ink-muted);
  }
</style>
</head>
<body>

<header class="studio-header">
  <div class="header-inner">
    <div class="masthead">
      <div class="brand">
        <div class="brand-mark" aria-hidden="true">
          <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M3 21h18"/><path d="M5 21V7l8-4v18"/><path d="M19 21V11l-6-4"/><path d="M9 9v.01"/><path d="M9 13v.01"/><path d="M9 17v.01"/>
          </svg>
        </div>
        <div>
          <h1 class="brand-title">Singapore BIM Compliance Studio</h1>
          <div class="brand-sub" id="corpusSummary">
             BCA Accessibility 2025 · BCA Approved Document V7.08 · LTA Vehicle Parking · SCDF Fire Code 2023 · CORENET X BIM Specs
          </div>
        </div>
      </div>

      <div class="header-actions">
        <div class="indexer-pill" id="activeIndexerPill">
          <span class="pulse-dot"></span>
          <span id="activeIndexerText">Indexing in progress…</span>
        </div>
        <button class="btn" onclick="copyChecklistMarkdown()" title="Copy clean compliance & BIM summary as Markdown">
          <span>📋 Copy Compliance Checklist</span>
        </button>
        <button class="btn" id="themeToggleBtn" onclick="toggleTheme()" title="Switch between Light Architectural Studio and Dark Blueprint Mode">
          <span id="themeToggleLabel">🌙 Dark Blueprint</span>
        </button>
      </div>
    </div>

    <!-- Hero Search Bar -->
    <div class="hero-search-wrap">
      <div class="search-input-box">
        <svg class="search-icon" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
          <circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>
        </svg>
        <input
          id="q"
          type="text"
          value="carpark headroom"
          placeholder='Ask or search any building element: e.g. "carpark headroom", "accessible toilet", "ramp slope", "exit staircase"...'
          onkeydown="if(event.key==='Enter') runSearch()"
        />
        <div class="search-kbd">
          <button class="clear-btn" onclick="clearSearch()" title="Clear search" aria-label="Clear search">×</button>
          <span class="kbd-hint">/</span>
        </div>
      </div>
      <button class="btn btn-primary" onclick="runSearch()">Search Codes &amp; BIM</button>
    </div>

    <!-- Guided Real-World Design Scenario Cards -->
    <div class="scenarios-section">
      <div class="scenarios-label">Real-World Design Scenarios — Click to Explore</div>
      <div class="scenario-grid" id="scenarioGrid">
        <button class="scenario-card" data-q="accessible toilet alarm" onclick="pickScenario('accessible toilet alarm', this)">
          <span class="scenario-emoji">🚻</span>
          <div>
            <div class="scenario-title">Accessible Washroom &amp; Alarms</div>
            <div class="scenario-desc">Cubicle sizes, grab bars, call bell &amp; visual fire alarm</div>
          </div>
        </button>
        <button class="scenario-card active" data-q="carpark headroom" onclick="pickScenario('carpark headroom', this)">
          <span class="scenario-emoji">🚗</span>
          <div>
            <div class="scenario-title">Carpark Headroom, Lots &amp; Ramps</div>
            <div class="scenario-desc">2.2m soffit clearance, parking bays &amp; LTA–BCA links</div>
          </div>
        </button>
        <button class="scenario-card" data-q="staircase handrail barrier" onclick="pickScenario('staircase handrail barrier', this)">
          <span class="scenario-emoji">🪜</span>
          <div>
            <div class="scenario-title">Staircases, Handrails &amp; Barriers</div>
            <div class="scenario-desc">Pitch-line headroom, risers, treads &amp; guardrails</div>
          </div>
        </button>
        <button class="scenario-card" data-q="door clear width fire exit" onclick="pickScenario('door clear width fire exit', this)">
          <span class="scenario-emoji">🚪</span>
          <div>
            <div class="scenario-title">Doors, Clear Width &amp; Fire Exits</div>
            <div class="scenario-desc">850mm clear opening, self-closers &amp; exit doors</div>
          </div>
        </button>
        <button class="scenario-card" data-q="lift elevator lobby" onclick="pickScenario('lift elevator lobby', this)">
          <span class="scenario-emoji">🛗</span>
          <div>
            <div class="scenario-title">Lifts &amp; Lobby Clearances</div>
            <div class="scenario-desc">Passenger lift cars, lobby turning &amp; fire lifts</div>
          </div>
        </button>
      </div>
    </div>

    <!-- Workspace Modes + Live Agency Filter Pills -->
    <div class="filter-and-modes">
      <div class="mode-tabs" role="tablist">
        <button class="mode-tab active" id="tabBtn-rules" onclick="switchWorkspaceMode('rules')">
          <span>📋 Compliance Rules &amp; Answers</span>
          <span class="count-pill" id="modeBadgeRules">0</span>
        </button>
        <button class="mode-tab" id="tabBtn-graph" onclick="switchWorkspaceMode('graph')">
          <span>🕸️ Interactive Knowledge Graph</span>
          <span class="count-pill" id="modeBadgeGraph">0</span>
        </button>
        <button class="mode-tab" id="tabBtn-bim" onclick="switchWorkspaceMode('bim')">
          <span>🏗️ BIM Modeler Handoff (CORENET X)</span>
          <span class="count-pill" id="modeBadgeBim">0</span>
        </button>
      </div>

      <div class="agency-pill-row" id="headerAgencyPills"></div>
    </div>
  </div>
</header>

<main class="workspace">
  <!-- ========================================================================
       MODE 1: COMPLIANCE RULES & ANSWERS
       ======================================================================== -->
  <section class="mode-panel active" id="panel-rules">
    <div class="coverage-strip" id="coverageStrip"></div>

    <div class="rules-toolbar">
      <div class="subfilter-group" id="ruleTypeFilters">
        <button class="subfilter-btn active" onclick="setRuleSubfilter('all', this)">All Matched Rules</button>
        <button class="subfilter-btn" onclick="setRuleSubfilter('checks', this)">Verified BIM &amp; Cross-Code Checks</button>
        <button class="subfilter-btn" onclick="setRuleSubfilter('clauses', this)">Code Clauses &amp; Tables</button>
        <button class="subfilter-btn" onclick="setRuleSubfilter('excerpts', this)">Official PDF Page Excerpts</button>
      </div>
      <div class="synonym-hint" id="expandedTermsLine"></div>
    </div>

    <div id="rulesContainer"></div>
  </section>

  <!-- ========================================================================
       MODE 2: INTERACTIVE KNOWLEDGE GRAPH EXPLORER
       ======================================================================== -->
  <section class="mode-panel" id="panel-graph">
    <div class="graph-shell">
      <div class="graph-stage-card">
        <div class="graph-toolbar">
          <div class="graph-legend" id="graphLegend">
            <span class="legend-item" onclick="toggleGraphGroup('BCA_COA', this)"><span class="agency-dot dot-sky"></span>BCA Accessibility 2025</span>
            <span class="legend-item" onclick="toggleGraphGroup('BCA_AD', this)"><span class="agency-dot dot-emerald"></span>BCA Approved Document V7.08</span>
            <span class="legend-item" onclick="toggleGraphGroup('LTA', this)"><span class="agency-dot dot-violet"></span>LTA Vehicle Parking</span>
            <span class="legend-item" onclick="toggleGraphGroup('SCDF', this)"><span class="agency-dot dot-coral"></span>SCDF Fire Code 2023</span>
            <span class="legend-item" onclick="toggleGraphGroup('IFCSG', this)"><span class="agency-dot dot-amber"></span>CORENET X BIM Specs</span>
          </div>
          <div style="display:flex;gap:6px;align-items:center;">
            <button class="btn btn-sm" onclick="zoomGraph(1.22)" title="Zoom In">＋</button>
            <button class="btn btn-sm" onclick="zoomGraph(0.82)" title="Zoom Out">－</button>
            <button class="btn btn-sm" onclick="resetGraphView()">Reset View</button>
            <button class="btn btn-sm" onclick="downloadGraphPng()">⬇ Download PNG</button>
          </div>
        </div>
        <div class="graph-canvas-wrap" id="graphCanvasWrap">
          <canvas id="kgCanvas"></canvas>
          <div class="graph-hint-bar">
            Drag nodes to rearrange · Scroll to zoom · Click any node to inspect full clause &amp; cross-agency links
          </div>
        </div>
      </div>

      <aside class="graph-inspector" id="graphInspector">
        <div class="empty-state">Click any node in the Knowledge Graph to inspect its clause requirements, PDF source, and connected neighbors.</div>
      </aside>
    </div>
  </section>

  <!-- ========================================================================
       MODE 3: BIM MODELER HANDOFF (CORENET X IFC+SG)
       ======================================================================== -->
  <section class="mode-panel" id="panel-bim">
    <div class="bim-header-card">
      <div>
        <div style="font-size:11.5px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--ink-muted);margin-bottom:6px;">
          BIM Authoring Software Lens
        </div>
        <div class="tool-selector" id="bimToolSelector">
          <button class="tool-tab active" onclick="setBimTool('ALL', this)">All Tools</button>
          <button class="tool-tab" onclick="setBimTool('revit', this)">Autodesk Revit</button>
          <button class="tool-tab" onclick="setBimTool('archicad', this)">Graphisoft Archicad</button>
          <button class="tool-tab" onclick="setBimTool('tekla', this)">Tekla Structures</button>
          <button class="tool-tab" onclick="setBimTool('bentley', this)">Bentley OpenBuildings</button>
          <button class="tool-tab" onclick="setBimTool('ifc4', this)">Pure IFC4 Schema</button>
        </div>
      </div>

      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
        <label style="font-size:12.5px;font-weight:600;color:var(--ink-secondary);">
          CORENET X Submission Agency:
          <select id="corenetAgencySelect" onchange="changeCorenetAgency(this.value)" style="margin-left:6px;padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:var(--bg);color:var(--ink);font-family:inherit;font-weight:600;">
            <option value="ALL">All CORENET X Agencies</option>
          </select>
        </label>
        <button class="btn" onclick="copyBimChecklistOnly()">📋 Copy BIM Checklist (Markdown)</button>
      </div>
    </div>

    <!-- Sub-navigation inside BIM Handoff -->
    <div class="rules-toolbar" style="margin-bottom:14px;">
      <div class="subfilter-group" id="bimSubTabs">
        <button class="subfilter-btn active" onclick="setBimSubTab('components', this)">BIM Components &amp; Classes</button>
        <button class="subfilter-btn" onclick="setBimSubTab('parameters', this)">CORENET X Property Sets &amp; Parameters</button>
        <button class="subfilter-btn" onclick="setBimSubTab('spaces', this)">Allowed Space &amp; Occupancy Values</button>
      </div>
      <div id="bimActiveCompFilter"></div>
    </div>

    <div id="bimContainer"></div>
  </section>
</main>

<!-- Slide-Over Clause Detail Drawer -->
<div class="drawer-backdrop" id="drawerBackdrop" onclick="closeClauseDrawer()"></div>
<aside class="clause-drawer" id="clauseDrawer" aria-label="Clause Detail Inspector">
  <div id="clauseDrawerBody"></div>
</aside>

<!-- Toast Notification -->
<div class="studio-toast" id="studioToast" role="status" aria-live="polite"></div>

<script>
/* ============================================================================
   STATE & AGENCY METADATA (ZERO CRYPTIC ACRONYMS)
   ============================================================================ */
const AGENCY_META = {
  ALL:     { label: "All Agencies",                short: "All Agencies",       badgeCls: "neutral", dotCls: "" },
  BCA_COA: { label: "BCA Accessibility 2025",      short: "BCA Accessibility",  badgeCls: "sky",     dotCls: "dot-sky" },
  BCA_AD:  { label: "BCA Approved Document V7.08", short: "BCA Approved Doc",   badgeCls: "emerald", dotCls: "dot-emerald" },
  LTA:     { label: "LTA Vehicle Parking",         short: "LTA Parking",        badgeCls: "violet",  dotCls: "dot-violet" },
  SCDF:    { label: "SCDF Fire Code 2023",         short: "SCDF Fire",          badgeCls: "coral",   dotCls: "dot-coral" },
  IFCSG:   { label: "CORENET X BIM Specs",         short: "CORENET X BIM",      badgeCls: "amber",   dotCls: "dot-amber" },
};

let currentData = null;
let workspaceMode = "rules";       // 'rules' | 'graph' | 'bim'
let activeRegAgency = "ALL";       // 'ALL' | 'BCA_COA' | 'BCA_AD' | 'LTA' | 'SCDF'
let ruleSubfilter = "all";         // 'all' | 'checks' | 'clauses' | 'excerpts'
let expandedAgencyGroups = {};     // tracks 'Show all X rules' per agency in ALL view
let expandedCards = {};            // tracks expanded long clauses

let bimTool = "ALL";               // 'ALL' | 'revit' | 'archicad' | 'tekla' | 'bentley' | 'ifc4'
let bimSubTab = "components";      // 'components' | 'parameters' | 'spaces'
let corenetAgency = "ALL";
let selectedBimComponent = null;
let paramSearchFilter = "";

/* ============================================================================
   THEME MANAGEMENT (Light Architectural Studio default + Dark Blueprint Mode)
   ============================================================================ */
function initTheme() {
  const saved = localStorage.getItem("sg_bim_studio_theme") || "light";
  applyTheme(saved);
}

function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("sg_bim_studio_theme", theme);
  const lbl = document.getElementById("themeToggleLabel");
  if (lbl) {
    lbl.textContent = theme === "dark" ? "☀️ Light Studio" : "🌙 Dark Blueprint";
  }
  if (workspaceMode === "graph") requestGraphRender();
}

function toggleTheme() {
  const cur = document.documentElement.getAttribute("data-theme") || "light";
  applyTheme(cur === "dark" ? "light" : "dark");
}

function showToast(msg) {
  const el = document.getElementById("studioToast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.remove("show"), 2600);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, m => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[m]));
}

function jsAttr(s) {
  return esc(JSON.stringify(String(s ?? "")));
}

/* Keyboard shortcut '/' to focus search */
document.addEventListener("keydown", e => {
  if (e.key === "/" && document.activeElement.tagName !== "INPUT" && document.activeElement.tagName !== "TEXTAREA") {
    e.preventDefault();
    const inp = document.getElementById("q");
    inp.focus();
    inp.select();
  } else if (e.key === "Escape") {
    closeClauseDrawer();
  }
});

/* ============================================================================
   SMART FORMATTERS: THRESHOLDS, DIMENSIONS & MARKDOWN PIPE TABLES
   ============================================================================ */
function humanizeKey(k) {
  return String(k)
    .replace(/_mm$/i, "")
    .replace(/^min_/, "Min ")
    .replace(/^max_/, "Max ")
    .replace(/_/g, " ")
    .replace(/\baffl\b/gi, "AFFL")
    .replace(/\bwc\b/gi, "WC")
    .replace(/\bifc\b/gi, "IFC")
    .replace(/\b\w/g, c => c.toUpperCase());
}

function formatThresholdBadges(threshold, unit) {
  if (!threshold || typeof threshold !== "object") return "";
  const pills = [];
  const used = new Set();
  const keys = Object.keys(threshold);

  // Pair *_min_mm and *_max_mm into clean range badges e.g. 'Wall Centreline: 460–480 mm'
  for (const k of keys) {
    if (used.has(k)) continue;
    const minMatch = k.match(/^(.+)_min_mm$/);
    if (minMatch) {
      const base = minMatch[1];
      const maxKey = `${base}_max_mm`;
      if (maxKey in threshold) {
        used.add(k);
        used.add(maxKey);
        pills.push(`<span class="req-pill">${esc(humanizeKey(base))}: ${esc(threshold[k])}–${esc(threshold[maxKey])} mm</span>`);
        continue;
      }
    }
  }

  for (const k of keys) {
    if (used.has(k)) continue;
    const val = threshold[k];
    const isMm = k.endsWith("_mm") || unit === "mm";

    if (typeof val === "boolean") {
      if (val) {
        pills.push(`<span class="req-pill bool-pill">✓ ${esc(humanizeKey(k))}</span>`);
      }
    } else if (Array.isArray(val)) {
      if (val.length === 2 && val.every(x => typeof x === "number")) {
        pills.push(`<span class="req-pill">${esc(humanizeKey(k))}: ${val[0]} × ${val[1]}${isMm ? " mm" : ""}</span>`);
      } else {
        pills.push(`<span class="req-pill">${esc(humanizeKey(k))}: ${esc(val.join(", "))}</span>`);
      }
    } else if (typeof val === "number") {
      const suffix = k.endsWith("_mm") ? " mm" : (unit && !["boolean_and_enum", "clause_table", "count"].includes(unit) ? ` ${unit}` : "");
      pills.push(`<span class="req-pill">${esc(humanizeKey(k))}: ${val}${esc(suffix)}</span>`);
    } else if (typeof val === "string") {
      pills.push(`<span class="req-pill">${esc(humanizeKey(k))}: ${esc(val)}</span>`);
    }
  }
  return pills.join("");
}

function highlightMeasurements(safeHtmlText) {
  // Runs ONLY on already-escaped text segments (never inside HTML tag attributes)
  return safeHtmlText
    // Compound dimensions e.g. 6.2m long x 2.6m wide, 1800mm x 2100mm
    .replace(
      /\b(\d[\d,]*(?:\.\d+)?\s*(?:mm|cm|m)\s*(?:long|wide|high|deep|clear)?\s*[x×]\s*\d[\d,]*(?:\.\d+)?\s*(?:mm|cm|m)(?:\s*(?:long|wide|high|deep|clear))?)\b/gi,
      '<mark class="dim-hl">$1</mark>'
    )
    // Slope / gradient ratios e.g. 1:12, 1:10, 1:20
    .replace(/\b(1\s*:\s*\d+(?:\.\d+)?)\b/g, '<mark class="dim-hl">$1</mark>')
    // Standard numeric measurements with units
    .replace(
      /\b(\d[\d,]*(?:\.\d+)?\s*(?:mm|cm|m|metres?|meters?|square\s+metres?|sq\.?\s*m|m²|m2|m\/min|cars\/hr|lux|kPa|hrs?|hours?|mins?|minutes?|°|%))(?![a-zA-Z])/gi,
      '<mark class="dim-hl">$1</mark>'
    );
}

function normalizeFlattenedPipeTables(raw) {
  let s = String(raw ?? "");
  // Clean PDF diagram divider lines
  s = s.replace(/_{6,}/g, "\n");
  // Split [EXTRACTED STRUCTURED TABLES] marker cleanly onto new block
  s = s.replace(/\[EXTRACTED STRUCTURED TABLES\]\s*/gi, "\n\n");

  // Detect single-line flattened pipe tables containing | --- | --- | ...
  return s.split("\n").map(line => {
    const sepMatch = line.match(/\|\s*---(?:\s*\|\s*---)+\s*\|/);
    if (!sepMatch) return line;
    const ncols = (sepMatch[0].match(/---/g) || []).length;
    if (ncols < 2) return line;

    const firstPipe = line.indexOf("|");
    const prefix = firstPipe > 0 ? line.slice(0, firstPipe).trim() : "";
    const pipeBody = line.slice(firstPipe).trim();
    const rawTokens = pipeBody.split("|");
    if (rawTokens.length && rawTokens[0].trim() === "") rawTokens.shift();
    if (rawTokens.length && rawTokens[rawTokens.length - 1].trim() === "") rawTokens.pop();

    // Stride ncols + 1 reconstructs flattened '| c1 | c2 | | --- | --- | | r1 | r2 |' rows
    if (rawTokens.length >= ncols * 2 + 1) {
      const rows = [];
      let idx = 0;
      while (idx + ncols <= rawTokens.length) {
        const rowCells = rawTokens.slice(idx, idx + ncols).map(c => c.trim());
        rows.push("| " + rowCells.join(" | ") + " |");
        idx += ncols;
        if (idx < rawTokens.length && rawTokens[idx].trim() === "") {
          idx += 1;
        }
      }
      return (prefix ? prefix + "\n" : "") + rows.join("\n");
    }
    return line;
  }).join("\n");
}

function buildHtmlTableFromPipeLines(pipeLines) {
  const parsedRows = pipeLines.map(ln => {
    const parts = ln.trim().split("|");
    if (parts.length && parts[0].trim() === "") parts.shift();
    if (parts.length && parts[parts.length - 1].trim() === "") parts.pop();
    return parts.map(c => c.trim());
  }).filter(r => r.length > 0);

  if (parsedRows.length < 2) return null;
  const isSepRow = row => row.every(c => /^:?-{2,}:?$/.test(c) || c === "");
  const sepIdx = parsedRows.findIndex((r, i) => i >= 0 && r.some(c => /^:?-{2,}:?$/.test(c)) && isSepRow(r));

  let headerRow = null;
  let bodyRows = [];
  if (sepIdx === 1) {
    headerRow = parsedRows[0];
    bodyRows = parsedRows.slice(2).filter(r => !isSepRow(r));
  } else if (sepIdx === 0 && parsedRows.length > 1) {
    headerRow = parsedRows[1];
    bodyRows = parsedRows.slice(2).filter(r => !isSepRow(r));
  } else {
    headerRow = parsedRows[0];
    bodyRows = parsedRows.slice(1).filter(r => !isSepRow(r));
  }

  const maxCols = Math.max(headerRow.length, ...bodyRows.map(r => r.length));
  if (maxCols === 0) return null;

  // Prune completely blank spacer columns from PDF table extraction
  const keepCols = [];
  for (let c = 0; c < maxCols; c++) {
    const hVal = (headerRow[c] || "").trim();
    const anyBody = bodyRows.some(r => (r[c] || "").trim() !== "");
    if (hVal !== "" || anyBody) keepCols.push(c);
  }
  if (!keepCols.length) return null;

  const thHtml = keepCols.map(c => `<th>${highlightMeasurements(esc(headerRow[c] || ""))}</th>`).join("");
  const tbHtml = bodyRows
    .filter(r => keepCols.some(c => (r[c] || "").trim() !== ""))
    .map(r => `<tr>${keepCols.map(c => `<td>${highlightMeasurements(esc(r[c] || ""))}</td>`).join("")}</tr>`)
    .join("");

  return `<div class="md-table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`;
}

function renderRichClauseContent(rawText, cardId, allowCollapse = true) {
  let text = String(rawText ?? "").trim();
  if (!text) return { sectionBadge: "", html: "" };

  // Extract leading [Section X - ..., p. Y] or [Chapter 2 - ...] bracket tag
  let sectionBadge = "";
  const secMatch = text.match(/^\[([^\]]+)\]\s*/);
  if (secMatch) {
    sectionBadge = secMatch[1].replace(/,\s*p\.\s*[\d,\s]+$/i, "").trim();
    text = text.slice(secMatch[0].length).trim();
  }
  // Clean boilerplate 'Structured requirement table on PDF p.X (AxB):'
  text = text.replace(/^Structured requirement table on PDF p\.\d+\s*\([^)]+\):\s*/i, "");

  const normalized = normalizeFlattenedPipeTables(text);
  const lines = normalized.split("\n");

  const blocks = [];
  let proseBuf = [];
  let pipeBuf = [];

  const flushProse = () => {
    if (!proseBuf.length) return;
    const joined = proseBuf.join(" ").replace(/\s{2,}/g, " ").trim();
    if (joined) blocks.push({ type: "prose", text: joined });
    proseBuf = [];
  };
  const flushTable = () => {
    if (!pipeBuf.length) return;
    if (pipeBuf.length >= 2) {
      const tblHtml = buildHtmlTableFromPipeLines(pipeBuf);
      if (tblHtml) {
        blocks.push({ type: "table", html: tblHtml });
        pipeBuf = [];
        return;
      }
    }
    // Fallback if single stray pipe line
    proseBuf.push(pipeBuf.join(" ").replace(/\|/g, " · "));
    pipeBuf = [];
  };

  for (const ln of lines) {
    const t = ln.trim();
    if (!t) {
      flushTable();
      flushProse();
      continue;
    }
    const pipeCount = (t.match(/\|/g) || []).length;
    if (t.startsWith("|") && pipeCount >= 2) {
      flushProse();
      pipeBuf.push(t);
    } else if (pipeCount >= 3 && /P\s*a\s*g\s*e\s*\|\s*\d+/i.test(t)) {
      // Clean LTA diagram header strip
      const cleaned = t.replace(/Code of Practice[^|]+\|\s*P\s*a\s*g\s*e\s*\|\s*\d+\s*\|?/gi, "").replace(/\|/g, " · ").trim();
      if (cleaned) proseBuf.push(cleaned);
    } else {
      flushTable();
      proseBuf.push(t);
    }
  }
  flushTable();
  flushProse();

  const isExpanded = !!expandedCards[cardId] || !allowCollapse;
  const totalProseChars = blocks.filter(b => b.type === "prose").reduce((acc, b) => acc + b.text.length, 0);
  const hasTable = blocks.some(b => b.type === "table");
  const needsCollapse = allowCollapse && (totalProseChars > 340 || (hasTable && blocks.length > 1 && totalProseChars > 180));

  if (needsCollapse && !isExpanded) {
    const firstProse = blocks.find(b => b.type === "prose");
    const previewTxt = firstProse ? firstProse.text.slice(0, 310) + (firstProse.text.length > 310 ? "…" : "") : "";
    const previewHtml = previewTxt
      ? `<div class="clause-prose"><p>${highlightMeasurements(esc(previewTxt))}</p></div>`
      : (blocks[0]?.type === "table" ? blocks[0].html : "");
    const btnLabel = hasTable ? "Show full clause & structured table ▾" : "Read full clause text ▾";
    return {
      sectionBadge,
      html: `${previewHtml}<button class="expand-toggle-btn" onclick="toggleCardExpand(${jsAttr(cardId)})">${btnLabel}</button>`
    };
  }

  const fullHtml = blocks.map(b =>
    b.type === "table"
      ? b.html
      : `<div class="clause-prose"><p>${highlightMeasurements(esc(b.text))}</p></div>`
  ).join("");

  const collapseBtn = needsCollapse
    ? `<button class="expand-toggle-btn" onclick="toggleCardExpand(${jsAttr(cardId)})">Show less ▴</button>`
    : "";

  return { sectionBadge, html: fullHtml + collapseBtn };
}

function toggleCardExpand(cardId) {
  expandedCards[cardId] = !expandedCards[cardId];
  renderRulesMode();
}

/* ============================================================================
   SEARCH & NAVIGATION CONTROLLERS
   ============================================================================ */
function clearSearch() {
  const inp = document.getElementById("q");
  inp.value = "";
  inp.focus();
}

function pickScenario(queryText, btnEl) {
  document.querySelectorAll(".scenario-card").forEach(b => b.classList.remove("active"));
  if (btnEl) btnEl.classList.add("active");
  document.getElementById("q").value = queryText;
  activeRegAgency = "ALL";
  expandedAgencyGroups = {};
  runSearch();
}

function switchWorkspaceMode(mode) {
  workspaceMode = mode;
  ["rules", "graph", "bim"].forEach(m => {
    document.getElementById(`tabBtn-${m}`).classList.toggle("active", m === mode);
    document.getElementById(`panel-${m}`).classList.toggle("active", m === mode);
  });
  if (mode === "graph") {
    resizeGraphCanvas();
    if (!kgState.initializedForQuery && currentData) {
      initForceGraph(currentData.graph);
    } else {
      requestGraphRender();
    }
  }
}

function setRegAgency(agKey) {
  activeRegAgency = agKey;
  renderHeaderAgencyPills();
  renderCoverageStrip();
  renderRulesMode();
  if (workspaceMode === "graph") requestGraphRender();
}

function setRuleSubfilter(sub, btn) {
  ruleSubfilter = sub;
  document.querySelectorAll("#ruleTypeFilters .subfilter-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  renderRulesMode();
}

function computeAgencyCounts(d) {
  if (!d) return { ALL: 0, BCA_COA: 0, BCA_AD: 0, LTA: 0, SCDF: 0 };
  const bcaCheckCount = (d.bridge_checks || []).filter(c => c.authority !== "SCDF").length
    + (d.multicode_clauses || []).filter(c => c.authority === "BCA").length;
  const scdfCheckCount = (d.bridge_checks || []).filter(c => c.authority === "SCDF").length
    + (d.multicode_clauses || []).filter(c => c.authority === "SCDF").length;

  const bcaCoa = bcaCheckCount + (d.bca_clauses || []).length + (d.bca_measurements || []).slice(0, 6).length;
  const bcaAd = (d.ad_clauses || []).length;
  const lta = (d.lta_clauses || []).length;
  const scdf = scdfCheckCount + (d.scdf_clauses || []).length + ((d.scdf_clauses || []).length ? 0 : (d.scdf_pages || []).slice(0, 8).length);
  return {
    ALL: bcaCoa + bcaAd + lta + scdf,
    BCA_COA: bcaCoa,
    BCA_AD: bcaAd,
    LTA: lta,
    SCDF: scdf,
  };
}

async function runSearch() {
  const q = document.getElementById("q").value.trim();
  if (!q) return;

  // Highlight matching scenario card if exact match
  document.querySelectorAll(".scenario-card").forEach(card => {
    card.classList.toggle("active", card.getAttribute("data-q") === q.toLowerCase());
  });

  const res = await fetch(`/api/search?q=${encodeURIComponent(q)}&agency=${encodeURIComponent(corenetAgency)}`);
  currentData = await res.json();
  expandedCards = {};
  kgState.initializedForQuery = false;

  const s = currentData.stats || {};
  document.getElementById("corpusSummary").textContent =
    `BCA Accessibility 2025 (${s.bca_pages || 116}p) · BCA Approved Document V7.08 (${s.ad_entities || 0} clauses) · LTA Vehicle Parking (${s.lta_entities || 0} clauses) · SCDF Fire Code 2023 (${s.scdf_pages || 540}p) · CORENET X BIM (${s.ifcsg_components || 0} components)`;

  populateCorenetAgencyDropdown(s.agencies || []);

  const counts = computeAgencyCounts(currentData.design);
  const gNodes = (currentData.graph && currentData.graph.nodes) ? currentData.graph.nodes.length : 0;
  const gEdges = (currentData.graph && currentData.graph.edges) ? currentData.graph.edges.length : 0;
  const bimComps = (currentData.ifcsg && currentData.ifcsg.components) ? currentData.ifcsg.components.length : 0;

  document.getElementById("modeBadgeRules").textContent = counts.ALL;
  document.getElementById("modeBadgeGraph").textContent = `${gNodes} nodes · ${gEdges} links`;
  document.getElementById("modeBadgeBim").textContent = `${bimComps} components`;

  const exp = currentData.expanded_terms || [];
  document.getElementById("expandedTermsLine").textContent = exp.length
    ? `Related search concepts included: ${exp.slice(0, 9).join(", ")}${exp.length > 9 ? "…" : ""}`
    : "";

  renderHeaderAgencyPills();
  renderCoverageStrip();
  renderRulesMode();
  renderBimMode();

  if (workspaceMode === "graph") {
    initForceGraph(currentData.graph);
  }
}

function renderHeaderAgencyPills() {
  if (!currentData) return;
  const counts = computeAgencyCounts(currentData.design);
  const order = ["ALL", "BCA_COA", "BCA_AD", "LTA", "SCDF"];
  document.getElementById("headerAgencyPills").innerHTML = order.map(k => {
    const m = AGENCY_META[k];
    const active = activeRegAgency === k ? "active" : "";
    const dot = m.dotCls ? `<span class="agency-dot ${m.dotCls}"></span>` : "";
    return `<button class="agency-filter-pill ${active}" onclick="setRegAgency('${k}')">${dot}${esc(m.short)} <span>(${counts[k]})</span></button>`;
  }).join("");
}

function renderCoverageStrip() {
  if (!currentData) return;
  const counts = computeAgencyCounts(currentData.design);
  const items = [
    { key: "ALL",     sub: "Combined multi-agency view" },
    { key: "BCA_COA", sub: "Barrier-free & universal design" },
    { key: "BCA_AD",  sub: "Building safety, headroom & stairs" },
    { key: "LTA",     sub: "Parking lots, aisles, ramps & lifts" },
    { key: "SCDF",    sub: "Means of escape & fire protection" },
  ];
  document.getElementById("coverageStrip").innerHTML = items.map(it => {
    const m = AGENCY_META[it.key];
    const active = activeRegAgency === it.key ? "active" : "";
    return `
      <button class="cov-card ag-${it.key} ${active}" onclick="setRegAgency('${it.key}')">
        <div class="cov-top">
          <span class="cov-name">${esc(m.label)}</span>
          <span class="cov-num">${counts[it.key]}</span>
        </div>
        <div class="cov-sub">${esc(it.sub)}</div>
      </button>
    `;
  }).join("");
}

/* ============================================================================
   MODE 1 RENDERER: CLEAN SCANNABLE CARDS GROUPED BY REGULATORY AGENCY
   ============================================================================ */
function evalMethodPill(method) {
  if (method === "geometry_clearance") return `<span class="ag-badge amber">📐 3D Geometry Check</span>`;
  if (method === "property_lookup") return `<span class="ag-badge emerald">🏷️ BIM Property Check</span>`;
  return `<span class="ag-badge neutral">📄 Drawing / Submittal</span>`;
}

function renderBridgeCheckCard(chk) {
  const agKey = chk.authority === "SCDF" ? "SCDF" : "BCA_COA";
  const m = AGENCY_META[agKey];
  const threshHtml = formatThresholdBadges(chk.threshold, chk.unit);
  return `
    <article class="req-card ag-${agKey}">
      <div class="req-card-top">
        <div class="badge-row">
          <span class="ag-badge ${m.badgeCls}">${esc(m.label)}</span>
          <span class="ag-badge neutral">Clause ${esc(chk.code_ref)}</span>
          ${evalMethodPill(chk.evaluation_method)}
          <span class="mono-chip">${esc(chk.ifc_class)}</span>
        </div>
        ${chk.pdf_url ? `<a class="pdf-link-btn" href="${esc(chk.pdf_url)}" target="_blank" rel="noopener">Open Official PDF (Page ${chk.pdf_page}) ↗</a>` : ""}
      </div>
      <h4 class="req-title">${esc(chk.title)}</h4>
      <div class="clause-prose"><p><strong>Applies when:</strong> ${highlightMeasurements(esc(chk.applies_when))}</p></div>
      ${threshHtml ? `<div class="threshold-box"><span class="threshold-label">Required Thresholds</span>${threshHtml}</div>` : ""}
      <div class="clause-prose">
        <p><strong>How to verify:</strong> ${highlightMeasurements(esc(chk.measurement_basis))}</p>
        ${chk.open_evidence_if_unmodeled ? `<p style="font-size:12.5px;color:var(--ink-muted);"><strong>If unmodeled in BIM:</strong> ${esc(chk.open_evidence_if_unmodeled)}</p>` : ""}
      </div>
    </article>
  `;
}

function renderMulticodeCard(mc) {
  const agKey = mc.authority === "SCDF" ? "SCDF" : (String(mc.edition).includes("Approved") ? "BCA_AD" : "BCA_COA");
  const m = AGENCY_META[agKey];
  const rich = renderRichClauseContent(mc.text, `mc_${mc.id}`);
  return `
    <article class="req-card ag-${agKey}">
      <div class="req-card-top">
        <div class="badge-row">
          <span class="ag-badge ${m.badgeCls}">${esc(m.label)}</span>
          <span class="ag-badge neutral">Clause ${esc(mc.code_ref)}</span>
          <span class="ag-badge neutral">${esc(mc.source_locator)}</span>
        </div>
        ${mc.source_url ? `<a class="pdf-link-btn" href="${esc(mc.source_url)}" target="_blank" rel="noopener">Open Official Source ↗</a>` : ""}
      </div>
      <div class="clause-prose"><p><strong>Applies when:</strong> ${highlightMeasurements(esc(mc.applies_when))}</p></div>
      ${rich.html}
    </article>
  `;
}

function friendlyEntityType(t) {
  const map = {
    CLAUSE: "Code Clause",
    TABLE: "Requirement Table",
    FIGURE: "Diagram / Figure",
    DIAGRAM: "Layout Diagram",
    MEASUREMENT: "Key Dimension",
    CONDITION: "Design Condition",
    SECTION: "Code Section",
    CHAPTER: "Code Chapter",
    STANDARD: "Referenced Standard",
  };
  return map[t] || t;
}

function renderStandardClauseCard(item, agKey, idx) {
  const m = AGENCY_META[agKey];
  const cardId = `${agKey}_${idx}_${item.title}`;
  const rich = renderRichClauseContent(item.description, cardId);
  const pageLabel = item.pages && item.pages.length ? `Page ${item.pages.slice(0, 3).join(", ")}` : "Official PDF";

  // Linked dimensions & elements (BCA / SCDF)
  const dimChips = (item.related_measurements || []).map(d =>
    `<span class="req-pill">${esc(d)}</span>`
  ).join("");

  // Clickable Cross-Agency Links (LTA -> BCA Approved Doc, or AD -> GPU Linked Clauses)
  let crossHtml = "";
  if (item.cross_ad && item.cross_ad.length) {
    const chips = item.cross_ad.map(rawStr => {
      const cleanTitle = rawStr.replace(/\s*\(\d+\.\d+\)\s*$/, "").trim();
      const scoreMatch = rawStr.match(/\((\d+\.\d+)\)/);
      const pct = scoreMatch ? `${Math.round(parseFloat(scoreMatch[1]) * 100)}% match` : "";
      return `<button class="cross-chip" onclick="openClauseInspector('BCA_AD', ${jsAttr(cleanTitle)})">🔗 BCA Approved Doc · ${esc(cleanTitle)}${pct ? ` (${pct})` : ""}</button>`;
    }).join("");
    crossHtml += `<div class="cross-links-bar"><span class="cross-label">Cross-Agency Alignment:</span>${chips}</div>`;
  }
  if (item.gpu_links && item.gpu_links.length) {
    const chips = item.gpu_links.map(lk =>
      `<button class="cross-chip sky" onclick="openClauseInspector('BCA_AD', ${jsAttr(lk)})">↗ ${esc(lk)}</button>`
    ).join("");
    crossHtml += `<div class="cross-links-bar"><span class="cross-label">Related Clauses &amp; Standards:</span>${chips}</div>`;
  }

  return `
    <article class="req-card ag-${agKey}">
      <div class="req-card-top">
        <div class="badge-row">
          <span class="ag-badge ${m.badgeCls}">${esc(m.label)}</span>
          <span class="ag-badge neutral">${esc(friendlyEntityType(item.type))}</span>
          ${rich.sectionBadge ? `<span class="ag-badge neutral">${esc(rich.sectionBadge)}</span>` : ""}
        </div>
        ${item.pdf_url ? `<a class="pdf-link-btn" href="${esc(item.pdf_url)}" target="_blank" rel="noopener">Open Official PDF (${esc(pageLabel)}) ↗</a>` : ""}
      </div>
      <h4 class="req-title">${esc(item.title)}</h4>
      ${dimChips ? `<div class="threshold-box"><span class="threshold-label">Linked Dimensions</span>${dimChips}</div>` : ""}
      ${rich.html}
      ${crossHtml}
    </article>
  `;
}

function renderPdfExcerptCard(p, agKey, idx) {
  const m = AGENCY_META[agKey];
  const rich = renderRichClauseContent(p.snippet, `pdf_${agKey}_${idx}`, false);
  const titleTxt = agKey === "SCDF"
    ? `${p.code_ref ? `Clause ${p.code_ref} — ` : ""}${p.chapter || p.title || "SCDF Fire Code Excerpt"}`
    : (p.title || `BCA Accessibility Code Excerpt`);
  return `
    <article class="req-card ag-${agKey}">
      <div class="req-card-top">
        <div class="badge-row">
          <span class="ag-badge ${m.badgeCls}">${esc(m.label)}</span>
          <span class="ag-badge neutral">PDF Page Excerpt</span>
        </div>
        ${p.pdf_url ? `<a class="pdf-link-btn" href="${esc(p.pdf_url)}" target="_blank" rel="noopener">Open Official PDF (Page ${p.page || "—"}) ↗</a>` : ""}
      </div>
      <h4 class="req-title">${esc(titleTxt)}</h4>
      ${rich.html}
    </article>
  `;
}

function renderAgencySection(agKey, cardsHtmlArray) {
  if (!cardsHtmlArray.length) return "";
  const m = AGENCY_META[agKey];
  const isAllView = activeRegAgency === "ALL";
  const isGroupExpanded = !!expandedAgencyGroups[agKey];
  const limit = (isAllView && !isGroupExpanded) ? 4 : cardsHtmlArray.length;
  const visible = cardsHtmlArray.slice(0, limit);
  const hiddenCount = cardsHtmlArray.length - visible.length;

  return `
    <div class="agency-group-block">
      <div class="agency-group-header">
        <h3 class="agency-group-title">
          <span class="agency-dot ${m.dotCls}" style="width:11px;height:11px;"></span>
          <span>${esc(m.label)}</span>
          <span class="count-pill">${cardsHtmlArray.length}</span>
        </h3>
        ${isAllView && cardsHtmlArray.length > 4 ? `
          <button class="btn btn-sm" onclick="toggleAgencyGroupExpand('${agKey}')">
            ${isGroupExpanded ? "Show compact preview ▴" : `Show all ${cardsHtmlArray.length} rules ▾`}
          </button>
        ` : ""}
      </div>
      <div class="req-grid">${visible.join("")}</div>
      ${hiddenCount > 0 ? `
        <div style="margin-top:10px;">
          <button class="btn btn-sm" onclick="toggleAgencyGroupExpand('${agKey}')">
            + View ${hiddenCount} more ${esc(m.label)} rules
          </button>
        </div>
      ` : ""}
    </div>
  `;
}

function toggleAgencyGroupExpand(agKey) {
  expandedAgencyGroups[agKey] = !expandedAgencyGroups[agKey];
  renderRulesMode();
}

function renderRulesMode() {
  if (!currentData || !currentData.design) return;
  const d = currentData.design;
  const container = document.getElementById("rulesContainer");
  let sectionsHtml = "";

  const wantAgency = k => activeRegAgency === "ALL" || activeRegAgency === k;
  const wantChecks = ruleSubfilter === "all" || ruleSubfilter === "checks";
  const wantClauses = ruleSubfilter === "all" || ruleSubfilter === "clauses";
  const wantExcerpts = ruleSubfilter === "excerpts";

  // 1. Verified Cross-Code & BIM Checks (shown prominently at top when matching)
  if (wantChecks && !wantExcerpts) {
    const checks = (d.bridge_checks || []).filter(c => wantAgency(c.authority === "SCDF" ? "SCDF" : "BCA_COA"));
    const mcs = (d.multicode_clauses || []).filter(c => {
      const k = c.authority === "SCDF" ? "SCDF" : (String(c.edition).includes("Approved") ? "BCA_AD" : "BCA_COA");
      return wantAgency(k);
    });
    const combined = [...checks.map(renderBridgeCheckCard), ...mcs.map(renderMulticodeCard)];
    if (combined.length) {
      sectionsHtml += `
        <div class="agency-group-block">
          <div class="agency-group-header">
            <h3 class="agency-group-title">
              <span>✨ Verified BIM &amp; Cross-Agency Compliance Checks</span>
              <span class="count-pill">${combined.length}</span>
            </h3>
          </div>
          <div class="req-grid">${combined.join("")}</div>
        </div>
      `;
    }
  }

  // 2. Per-Agency Clauses, Tables & Dimensions
  if (wantClauses) {
    if (wantAgency("BCA_COA")) {
      const items = [...(d.bca_clauses || []), ...(d.bca_measurements || []).slice(0, 6)];
      sectionsHtml += renderAgencySection("BCA_COA", items.map((it, i) => renderStandardClauseCard(it, "BCA_COA", i)));
    }
    if (wantAgency("BCA_AD")) {
      sectionsHtml += renderAgencySection("BCA_AD", (d.ad_clauses || []).map((it, i) => renderStandardClauseCard(it, "BCA_AD", i)));
    }
    if (wantAgency("LTA")) {
      sectionsHtml += renderAgencySection("LTA", (d.lta_clauses || []).map((it, i) => renderStandardClauseCard(it, "LTA", i)));
    }
    if (wantAgency("SCDF")) {
      const scdfCards = (d.scdf_clauses || []).length
        ? (d.scdf_clauses || []).map((it, i) => renderStandardClauseCard(it, "SCDF", i))
        : (d.scdf_pages || []).slice(0, 8).map((p, i) => renderPdfExcerptCard(p, "SCDF", i));
      sectionsHtml += renderAgencySection("SCDF", scdfCards);
    }
  }

  // 3. Official PDF Page Excerpts (explicit filter or supplemental when single agency selected)
  if (wantExcerpts || (activeRegAgency !== "ALL" && ruleSubfilter === "all")) {
    const excerptCards = [];
    if (wantAgency("BCA_COA")) {
      (d.pdf_pages || []).slice(0, 6).forEach((p, i) => excerptCards.push(renderPdfExcerptCard(p, "BCA_COA", i)));
    }
    if (wantAgency("SCDF")) {
      (d.scdf_pages || []).slice(0, 6).forEach((p, i) => excerptCards.push(renderPdfExcerptCard(p, "SCDF", i)));
    }
    if (excerptCards.length) {
      sectionsHtml += `
        <div class="agency-group-block">
          <div class="agency-group-header">
            <h3 class="agency-group-title">
              <span>📄 Official Source PDF Page Excerpts</span>
              <span class="count-pill">${excerptCards.length}</span>
            </h3>
          </div>
          <div class="req-grid">${excerptCards.join("")}</div>
        </div>
      `;
    }
  }

  if (!sectionsHtml) {
    sectionsHtml = `
      <div class="empty-state">
        <p style="font-size:15px;font-weight:700;color:var(--ink);margin:0 0 6px;">No matching rules under the current filter</p>
        <p style="margin:0 0 12px;">Try switching to <strong>All Agencies</strong> or <strong>All Matched Rules</strong> to inspect clauses across BCA, LTA, and SCDF.</p>
        <button class="btn" onclick="setRegAgency('ALL'); setRuleSubfilter('all', document.querySelector('#ruleTypeFilters .subfilter-btn'));">Reset Filters</button>
      </div>
    `;
  }
  container.innerHTML = sectionsHtml;
}

/* ============================================================================
   SLIDE-OVER CLAUSE INSPECTOR DRAWER (FOR CROSS-AGENCY CHIP CLICKS)
   ============================================================================ */
async function openClauseInspector(scope, rawTitle) {
  const cleanTitle = String(rawTitle || "").replace(/\s*\(\d+\.\d+\)\s*$/, "").trim();
  const drawer = document.getElementById("clauseDrawer");
  const backdrop = document.getElementById("drawerBackdrop");
  const body = document.getElementById("clauseDrawerBody");

  backdrop.classList.add("open");
  drawer.classList.add("open");
  body.innerHTML = `<div class="empty-state">Loading ${esc(cleanTitle)}…</div>`;

  try {
    const res = await fetch(`/api/entity?scope=${encodeURIComponent(scope)}&title=${encodeURIComponent(cleanTitle)}`);
    if (!res.ok) throw new Error("Not found");
    const rec = await res.json();
    const m = AGENCY_META[rec.agency_key] || AGENCY_META.BCA_AD;
    const rich = renderRichClauseContent(rec.description, `drawer_${cleanTitle}`, false);
    const pgTxt = rec.pages && rec.pages.length ? `Page ${rec.pages.join(", ")}` : "Official PDF";

    body.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
        <span class="ag-badge ${m.badgeCls}">${esc(rec.agency_label)}</span>
        <button class="btn btn-sm" onclick="closeClauseDrawer()">✕ Close</button>
      </div>
      <h3 style="margin:0 0 10px;font-family:'Fraunces',Georgia,serif;font-size:20px;">${esc(rec.title)}</h3>
      ${rich.sectionBadge ? `<div style="margin-bottom:10px;"><span class="ag-badge neutral">${esc(rich.sectionBadge)}</span></div>` : ""}
      <div style="display:flex;flex-wrap:wrap;gap:8px;margin-bottom:16px;">
        ${rec.pdf_url ? `<a class="btn btn-primary btn-sm" href="${esc(rec.pdf_url)}" target="_blank" rel="noopener">Open Official PDF (${esc(pgTxt)}) ↗</a>` : ""}
        <button class="btn btn-sm" onclick="pivotSearchFromDrawer(${jsAttr(rec.title)})">🔍 Search This Clause</button>
      </div>
      <div style="border-top:1px solid var(--border);padding-top:14px;">
        ${rich.html}
      </div>
    `;
  } catch (_) {
    body.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:14px;">
        <span class="ag-badge neutral">Referenced Standard / Clause</span>
        <button class="btn btn-sm" onclick="closeClauseDrawer()">✕ Close</button>
      </div>
      <h3 style="margin:0 0 12px;">${esc(cleanTitle)}</h3>
      <p style="color:var(--ink-secondary);">Click below to pivot your studio search to all clauses referencing <strong>${esc(cleanTitle)}</strong>.</p>
      <button class="btn btn-primary btn-sm" onclick="pivotSearchFromDrawer(${jsAttr(cleanTitle)})">🔍 Search "${esc(cleanTitle)}"</button>
    `;
  }
}

function closeClauseDrawer() {
  document.getElementById("drawerBackdrop").classList.remove("open");
  document.getElementById("clauseDrawer").classList.remove("open");
}

function pivotSearchFromDrawer(term) {
  closeClauseDrawer();
  document.getElementById("q").value = term;
  activeRegAgency = "ALL";
  runSearch();
}

/* ============================================================================
   MODE 2: VANILLA HTML5 CANVAS FORCE-DIRECTED KNOWLEDGE GRAPH ENGINE
   ============================================================================ */
const kgState = {
  nodes: [],
  edges: [],
  adj: new Map(),
  hiddenGroups: new Set(),
  selectedNode: null,
  hoveredNode: null,
  draggingNode: null,
  isPanning: false,
  panStartX: 0,
  panStartY: 0,
  camX: 0,
  camY: 0,
  zoom: 1,
  alpha: 0,
  rafId: null,
  initializedForQuery: false,
  pointerMoved: false,
};

function groupColorPalette() {
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  return {
    HUB:     { fill: dark ? "#F8FAFC" : "#141821", stroke: dark ? "#38BDF8" : "#0F4C81" },
    BCA_COA: { fill: dark ? "#38BDF8" : "#0284C7", stroke: dark ? "#BAE6FD" : "#0369A1" },
    BCA_AD:  { fill: dark ? "#34D399" : "#059669", stroke: dark ? "#A7F3D0" : "#047857" },
    LTA:     { fill: dark ? "#A78BFA" : "#7C3AED", stroke: dark ? "#DDD6FE" : "#5B21B6" },
    SCDF:    { fill: dark ? "#FB7185" : "#E11D48", stroke: dark ? "#FECDD3" : "#BE123C" },
    IFCSG:   { fill: dark ? "#FBBF24" : "#D97706", stroke: dark ? "#FDE68A" : "#B45309" },
  };
}

function resizeGraphCanvas() {
  const wrap = document.getElementById("graphCanvasWrap");
  const canvas = document.getElementById("kgCanvas");
  if (!wrap || !canvas) return;
  const rect = wrap.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  const w = Math.max(320, rect.width);
  const h = Math.max(520, rect.height);
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  canvas.dataset.logicalW = w;
  canvas.dataset.logicalH = h;
}

function initForceGraph(graphPayload) {
  resizeGraphCanvas();
  const canvas = document.getElementById("kgCanvas");
  const w = parseFloat(canvas.dataset.logicalW || 860);
  const h = parseFloat(canvas.dataset.logicalH || 600);

  const rawNodes = (graphPayload && graphPayload.nodes) ? graphPayload.nodes : [];
  const rawEdges = (graphPayload && graphPayload.edges) ? graphPayload.edges : [];

  // Sector angles keep agencies naturally organized while cross-agency bridges pull connected pairs together
  const sectorAngle = {
    BCA_COA: -Math.PI * 0.78,
    BCA_AD:  -Math.PI * 0.25,
    LTA:      Math.PI * 0.18,
    SCDF:     Math.PI * 0.72,
    IFCSG:    Math.PI * 0.48,
  };

  kgState.nodes = rawNodes.map((n, idx) => {
    const isHub = n.group === "HUB";
    const baseAng = sectorAngle[n.group] ?? (idx * 0.9);
    const spread = (idx % 7 - 3) * 0.22;
    const dist = isHub ? 0 : 155 + (idx % 4) * 38;
    const radius = isHub ? 17 : Math.max(8, Math.min(15, 6.5 + (n.weight || 5) * 1.05));
    return {
      ...n,
      x: w / 2 + Math.cos(baseAng + spread) * dist,
      y: h / 2 + Math.sin(baseAng + spread) * dist,
      vx: 0,
      vy: 0,
      r: radius,
      targetAng: baseAng,
    };
  });

  const byId = new Map(kgState.nodes.map(n => [n.id, n]));
  kgState.adj = new Map(kgState.nodes.map(n => [n.id, []]));
  kgState.edges = [];

  for (const e of rawEdges) {
    const s = byId.get(e.source);
    const t = byId.get(e.target);
    if (s && t) {
      kgState.edges.push({ ...e, sourceNode: s, targetNode: t });
      kgState.adj.get(s.id).push({ node: t, edge: e });
      kgState.adj.get(t.id).push({ node: s, edge: e });
    }
  }

  kgState.camX = 0;
  kgState.camY = 0;
  kgState.zoom = 1;
  kgState.alpha = 1.0;
  kgState.initializedForQuery = true;

  // Auto-select a high-value cross-agency or primary clause node for immediate inspection
  const preferred = kgState.nodes.find(n =>
    n.group !== "HUB" && (kgState.adj.get(n.id) || []).some(x => x.edge.kind === "cross_agency")
  ) || kgState.nodes.find(n => n.group !== "HUB") || kgState.nodes[0] || null;

  selectGraphNode(preferred, false);
  startSimulationLoop();
}

function startSimulationLoop() {
  if (kgState.rafId) cancelAnimationFrame(kgState.rafId);
  const tick = () => {
    if (kgState.alpha > 0.008 || kgState.draggingNode) {
      stepPhysics();
      kgState.alpha *= 0.965;
    }
    renderGraphCanvas();
    if (kgState.alpha > 0.008 || kgState.draggingNode) {
      kgState.rafId = requestAnimationFrame(tick);
    } else {
      kgState.rafId = null;
    }
  };
  kgState.rafId = requestAnimationFrame(tick);
}

function requestGraphRender() {
  if (!kgState.rafId) {
    renderGraphCanvas();
  }
}

function stepPhysics() {
  const canvas = document.getElementById("kgCanvas");
  const cx = parseFloat(canvas.dataset.logicalW || 860) / 2;
  const cy = parseFloat(canvas.dataset.logicalH || 600) / 2;
  const activeNodes = kgState.nodes.filter(n => !kgState.hiddenGroups.has(n.group));
  const kAlpha = Math.max(0.12, kgState.alpha);

  // 1. Pairwise Repulsion
  for (let i = 0; i < activeNodes.length; i++) {
    const a = activeNodes[i];
    for (let j = i + 1; j < activeNodes.length; j++) {
      const b = activeNodes[j];
      let dx = b.x - a.x;
      let dy = b.y - a.y;
      let distSq = dx * dx + dy * dy;
      if (distSq < 4) { dx = (Math.random() - 0.5) * 2; dy = (Math.random() - 0.5) * 2; distSq = 4; }
      const dist = Math.sqrt(distSq);
      const rep = (2400 * kAlpha) / distSq;
      const fx = (dx / dist) * rep;
      const fy = (dy / dist) * rep;
      a.vx -= fx; a.vy -= fy;
      b.vx += fx; b.vy += fy;
    }
  }

  // 2. Spring Attraction along Edges
  for (const e of kgState.edges) {
    const s = e.sourceNode;
    const t = e.targetNode;
    if (kgState.hiddenGroups.has(s.group) || kgState.hiddenGroups.has(t.group)) continue;
    const dx = t.x - s.x;
    const dy = t.y - s.y;
    const dist = Math.sqrt(dx * dx + dy * dy) || 1;
    const restLen = e.kind === "cross_agency" ? 115 : (e.kind === "bim_link" ? 130 : (e.kind === "code_rel" ? 105 : 175));
    const strength = e.kind === "cross_agency" ? 0.065 : (e.kind === "query_match" ? 0.024 : 0.042);
    const force = (dist - restLen) * strength * kAlpha;
    const fx = (dx / dist) * force;
    const fy = (dy / dist) * force;
    s.vx += fx; s.vy += fy;
    t.vx -= fx; t.vy -= fy;
  }

  // 3. Gentle Centering & Sector Gravity
  for (const n of activeNodes) {
    if (n === kgState.draggingNode) continue;
    if (n.group === "HUB") {
      n.vx += (cx - n.x) * 0.08 * kAlpha;
      n.vy += (cy - n.y) * 0.08 * kAlpha;
    } else {
      const tx = cx + Math.cos(n.targetAng) * 185;
      const ty = cy + Math.sin(n.targetAng) * 165;
      n.vx += (tx - n.x) * 0.008 * kAlpha;
      n.vy += (ty - n.y) * 0.008 * kAlpha;
    }
    n.vx *= 0.78;
    n.vy *= 0.78;
    n.x += n.vx;
    n.y += n.vy;
  }
}

function screenToWorld(sx, sy) {
  const canvas = document.getElementById("kgCanvas");
  const w = parseFloat(canvas.dataset.logicalW || 860);
  const h = parseFloat(canvas.dataset.logicalH || 600);
  return {
    x: (sx - w / 2 - kgState.camX) / kgState.zoom + w / 2,
    y: (sy - h / 2 - kgState.camY) / kgState.zoom + h / 2,
  };
}

function renderGraphCanvas(exportCtx = null, exportW = null, exportH = null) {
  const canvas = document.getElementById("kgCanvas");
  if (!canvas) return;
  const ctx = exportCtx || canvas.getContext("2d");
  const dpr = exportCtx ? 2 : (window.devicePixelRatio || 1);
  const w = exportW || parseFloat(canvas.dataset.logicalW || 860);
  const h = exportH || parseFloat(canvas.dataset.logicalH || 600);
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  const pal = groupColorPalette();

  ctx.save();
  if (!exportCtx) ctx.scale(dpr, dpr);

  // Studio / Blueprint Canvas Background + Coordinate Grid
  ctx.fillStyle = dark ? "#090E1A" : "#FBFBF9";
  ctx.fillRect(0, 0, w, h);

  ctx.strokeStyle = dark ? "rgba(56, 189, 248, 0.06)" : "rgba(20, 24, 33, 0.045)";
  ctx.lineWidth = 1;
  const step = 28;
  for (let gx = (kgState.camX % step); gx < w; gx += step) {
    ctx.beginPath(); ctx.moveTo(gx, 0); ctx.lineTo(gx, h); ctx.stroke();
  }
  for (let gy = (kgState.camY % step); gy < h; gy += step) {
    ctx.beginPath(); ctx.moveTo(0, gy); ctx.lineTo(w, gy); ctx.stroke();
  }

  ctx.translate(w / 2 + kgState.camX, h / 2 + kgState.camY);
  ctx.scale(kgState.zoom, kgState.zoom);
  ctx.translate(-w / 2, -h / 2);

  const focusNode = kgState.hoveredNode || kgState.selectedNode;
  const focusNeighborIds = new Set();
  if (focusNode) {
    focusNeighborIds.add(focusNode.id);
    for (const item of (kgState.adj.get(focusNode.id) || [])) {
      focusNeighborIds.add(item.node.id);
    }
  }

  // Draw Edges
  for (const e of kgState.edges) {
    const s = e.sourceNode;
    const t = e.targetNode;
    if (kgState.hiddenGroups.has(s.group) || kgState.hiddenGroups.has(t.group)) continue;

    const connectedToFocus = focusNode && (e.source === focusNode.id || e.target === focusNode.id);
    const dimmed = focusNode && !connectedToFocus;

    ctx.save();
    ctx.beginPath();
    ctx.moveTo(s.x, s.y);
    ctx.lineTo(t.x, t.y);

    if (e.kind === "cross_agency") {
      ctx.strokeStyle = dark ? "#34D399" : "#059669";
      ctx.lineWidth = connectedToFocus ? 3.0 : 2.1;
      ctx.setLineDash([6, 4]);
      ctx.globalAlpha = dimmed ? 0.16 : 0.92;
    } else if (e.kind === "bim_link") {
      ctx.strokeStyle = dark ? "#FBBF24" : "#D97706";
      ctx.lineWidth = connectedToFocus ? 2.4 : 1.5;
      ctx.globalAlpha = dimmed ? 0.12 : 0.72;
    } else if (e.kind === "code_rel") {
      ctx.strokeStyle = dark ? "#64748B" : "#94A3B8";
      ctx.lineWidth = connectedToFocus ? 2.2 : 1.4;
      ctx.globalAlpha = dimmed ? 0.12 : 0.65;
    } else {
      ctx.strokeStyle = dark ? "#334155" : "#CBD5E1";
      ctx.lineWidth = 1.0;
      ctx.globalAlpha = dimmed ? 0.07 : 0.42;
    }
    ctx.stroke();
    ctx.restore();
  }

  // Draw Nodes & Labels
  for (const n of kgState.nodes) {
    if (kgState.hiddenGroups.has(n.group)) continue;
    const agencyDimmed = activeRegAgency !== "ALL" && n.group !== "HUB" && n.group !== "IFCSG" && n.group !== activeRegAgency;
    const focusDimmed = focusNode && !focusNeighborIds.has(n.id);
    const alpha = (agencyDimmed || focusDimmed) ? 0.24 : 1.0;

    const colors = pal[n.group] || pal.BCA_COA;
    const isSelected = kgState.selectedNode && kgState.selectedNode.id === n.id;
    const isHovered = kgState.hoveredNode && kgState.hoveredNode.id === n.id;

    ctx.save();
    ctx.globalAlpha = alpha;

    if (isSelected || isHovered) {
      ctx.beginPath();
      ctx.arc(n.x, n.y, n.r + 6, 0, Math.PI * 2);
      ctx.fillStyle = colors.fill;
      ctx.globalAlpha = 0.24;
      ctx.fill();
      ctx.globalAlpha = alpha;
    }

    ctx.beginPath();
    ctx.arc(n.x, n.y, n.r, 0, Math.PI * 2);
    ctx.fillStyle = colors.fill;
    ctx.fill();
    ctx.lineWidth = isSelected ? 3 : 1.8;
    ctx.strokeStyle = isSelected ? (dark ? "#FFFFFF" : "#141821") : colors.stroke;
    ctx.stroke();

    // Crisp Pill-Backed Label
    if (kgState.zoom >= 0.62 || isSelected || isHovered || n.group === "HUB") {
      ctx.font = `${isSelected || n.group === "HUB" ? "700" : "600"} 11.5px "Plus Jakarta Sans", sans-serif`;
      const textW = ctx.measureText(n.label).width;
      const lx = n.x;
      const ly = n.y + n.r + 13;

      ctx.fillStyle = dark ? "rgba(11, 17, 30, 0.84)" : "rgba(255, 255, 255, 0.88)";
      const padX = 6;
      ctx.beginPath();
      ctx.roundRect(lx - textW / 2 - padX, ly - 9, textW + padX * 2, 17, 5);
      ctx.fill();

      ctx.fillStyle = dark ? "#F1F5F9" : "#141821";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(n.label, lx, ly);
    }
    ctx.restore();
  }

  ctx.restore();
}

function selectGraphNode(node, centerCamera = false) {
  kgState.selectedNode = node;
  if (centerCamera && node) {
    const canvas = document.getElementById("kgCanvas");
    const w = parseFloat(canvas.dataset.logicalW || 860);
    const h = parseFloat(canvas.dataset.logicalH || 600);
    kgState.camX = (w / 2 - node.x) * kgState.zoom;
    kgState.camY = (h / 2 - node.y) * kgState.zoom;
  }
  renderGraphInspector(node);
  requestGraphRender();
}

function selectNodeById(nid) {
  const found = kgState.nodes.find(n => n.id === nid);
  if (found) selectGraphNode(found, true);
}

function renderGraphInspector(node) {
  const el = document.getElementById("graphInspector");
  if (!node) {
    el.innerHTML = `<div class="empty-state">Click any node in the Knowledge Graph to inspect its clause text, PDF link, and connected neighbors.</div>`;
    return;
  }
  const m = AGENCY_META[node.group] || AGENCY_META.ALL;
  const rich = renderRichClauseContent(node.description, `g_${node.id}`, false);
  const nbrs = (kgState.adj.get(node.id) || []).filter(x => !kgState.hiddenGroups.has(x.node.group));
  const threshHtml = node.meta && node.meta.threshold ? formatThresholdBadges(node.meta.threshold, node.meta.unit) : "";
  const pgLabel = node.pages && node.pages.length ? `Page ${node.pages.slice(0, 3).join(", ")}` : "Source";

  el.innerHTML = `
    <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:8px;">
      <span class="ag-badge ${m.badgeCls}">${esc(node.agency_label)}</span>
      <span class="ag-badge neutral">${esc(friendlyEntityType(node.type))}</span>
    </div>
    <h3 style="margin:0 0 10px;font-family:'Fraunces',Georgia,serif;font-size:18.5px;line-height:1.3;">${esc(node.full_title)}</h3>

    <div style="display:flex;flex-wrap:wrap;gap:7px;margin-bottom:12px;">
      ${node.pdf_url ? `<a class="btn btn-primary btn-sm" href="${esc(node.pdf_url)}" target="_blank" rel="noopener">Open Official PDF (${esc(pgLabel)}) ↗</a>` : ""}
      ${node.group !== "HUB" ? `<button class="btn btn-sm" onclick="pivotSearchFromGraph(${jsAttr(node.full_title)})">🔍 Search This Node</button>` : ""}
      ${node.group === "IFCSG" ? `<button class="btn btn-sm" onclick="jumpToBimComponent(${jsAttr(node.label)})">🏗️ Open in BIM Handoff</button>` : ""}
    </div>

    ${threshHtml ? `<div class="threshold-box"><span class="threshold-label">Thresholds</span>${threshHtml}</div>` : ""}
    <div style="border-top:1px solid var(--border);padding-top:10px;">
      ${rich.html}
    </div>

    <div style="margin-top:16px;border-top:1px solid var(--border);padding-top:12px;">
      <div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.05em;color:var(--ink-muted);">
        Connected Graph Neighbors (${nbrs.length})
      </div>
      <div class="nbr-list">
        ${nbrs.map(({ node: nb, edge }) => {
          const nm = AGENCY_META[nb.group] || AGENCY_META.ALL;
          return `
            <button class="nbr-btn" onclick="selectNodeById(${jsAttr(nb.id)})">
              <span style="display:flex;align-items:center;gap:7px;min-width:0;">
                <span class="agency-dot ${nm.dotCls || ''}" style="${!nm.dotCls ? 'background:var(--ink);' : ''}"></span>
                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${esc(nb.full_title)}</span>
              </span>
              <span style="font-size:11px;color:var(--ink-muted);flex-shrink:0;">${esc(edge.label || "Linked")}</span>
            </button>
          `;
        }).join("")}
      </div>
    </div>
  `;
}

function pivotSearchFromGraph(title) {
  const clean = String(title).replace(/\([^)]*\)$/, "").trim();
  document.getElementById("q").value = clean;
  switchWorkspaceMode("rules");
  runSearch();
}

function jumpToBimComponent(compName) {
  selectedBimComponent = compName;
  bimSubTab = "parameters";
  switchWorkspaceMode("bim");
  document.querySelectorAll("#bimSubTabs .subfilter-btn").forEach((b, i) => b.classList.toggle("active", i === 1));
  renderBimMode();
}

function toggleGraphGroup(groupKey, el) {
  if (kgState.hiddenGroups.has(groupKey)) {
    kgState.hiddenGroups.delete(groupKey);
    el.classList.remove("muted-group");
  } else {
    kgState.hiddenGroups.add(groupKey);
    el.classList.add("muted-group");
  }
  kgState.alpha = 0.45;
  startSimulationLoop();
}

function zoomGraph(factor) {
  kgState.zoom = Math.max(0.38, Math.min(2.8, kgState.zoom * factor));
  requestGraphRender();
}

function resetGraphView() {
  kgState.camX = 0;
  kgState.camY = 0;
  kgState.zoom = 0.86;
  kgState.alpha = 0.6;
  startSimulationLoop();
}

function downloadGraphPng() {
  const canvas = document.getElementById("kgCanvas");
  const w = parseFloat(canvas.dataset.logicalW || 960);
  const h = parseFloat(canvas.dataset.logicalH || 640);
  const off = document.createElement("canvas");
  off.width = w * 2;
  off.height = h * 2;
  const octx = off.getContext("2d");
  octx.scale(2, 2);
  renderGraphCanvas(octx, w, h);

  // Stamp clean studio title bar on exported PNG
  const dark = document.documentElement.getAttribute("data-theme") === "dark";
  octx.fillStyle = dark ? "rgba(11,17,30,0.9)" : "rgba(255,255,255,0.92)";
  octx.fillRect(16, 16, 440, 44);
  octx.fillStyle = dark ? "#F8FAFC" : "#141821";
  octx.font = '700 14px "Plus Jakarta Sans", sans-serif';
  octx.fillText(`SG BIM Compliance Graph — "${currentData ? currentData.query : ""}"`, 28, 36);
  octx.font = '500 11px "Plus Jakarta Sans", sans-serif';
  octx.fillStyle = dark ? "#94A3B8" : "#6E7787";
  octx.fillText("BCA Accessibility · BCA Approved Doc · LTA Parking · SCDF Fire · CORENET X", 28, 52);

  const link = document.createElement("a");
  const slug = (currentData ? currentData.query : "graph").replace(/[^a-z0-9]+/gi, "_").toLowerCase();
  link.download = `sg_bim_knowledge_graph_${slug}.png`;
  link.href = off.toDataURL("image/png");
  link.click();
  showToast("✓ Downloaded high-resolution Knowledge Graph PNG");
}

/* Canvas Pointer Interactions (Drag, Pan, Zoom, Click, Hover) */
(function bindGraphEvents() {
  const canvas = document.getElementById("kgCanvas");
  if (!canvas) return;

  const hitTest = (sx, sy) => {
    const pt = screenToWorld(sx, sy);
    for (let i = kgState.nodes.length - 1; i >= 0; i--) {
      const n = kgState.nodes[i];
      if (kgState.hiddenGroups.has(n.group)) continue;
      const dx = pt.x - n.x;
      const dy = pt.y - n.y;
      if (dx * dx + dy * dy <= (n.r + 5) * (n.r + 5)) return n;
    }
    return null;
  };

  canvas.addEventListener("mousedown", e => {
    const rect = canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;
    kgState.pointerMoved = false;
    const hit = hitTest(sx, sy);
    if (hit) {
      kgState.draggingNode = hit;
      kgState.alpha = Math.max(kgState.alpha, 0.35);
      startSimulationLoop();
    } else {
      kgState.isPanning = true;
      kgState.panStartX = e.clientX - kgState.camX;
      kgState.panStartY = e.clientY - kgState.camY;
    }
  });

  window.addEventListener("mousemove", e => {
    if (workspaceMode !== "graph") return;
    const rect = canvas.getBoundingClientRect();
    const sx = e.clientX - rect.left;
    const sy = e.clientY - rect.top;

    if (kgState.draggingNode) {
      kgState.pointerMoved = true;
      const pt = screenToWorld(sx, sy);
      kgState.draggingNode.x = pt.x;
      kgState.draggingNode.y = pt.y;
      kgState.draggingNode.vx = 0;
      kgState.draggingNode.vy = 0;
      kgState.alpha = Math.max(kgState.alpha, 0.25);
      startSimulationLoop();
    } else if (kgState.isPanning) {
      kgState.pointerMoved = true;
      kgState.camX = e.clientX - kgState.panStartX;
      kgState.camY = e.clientY - kgState.panStartY;
      requestGraphRender();
    } else if (sx >= 0 && sy >= 0 && sx <= rect.width && sy <= rect.height) {
      const hit = hitTest(sx, sy);
      if (hit !== kgState.hoveredNode) {
        kgState.hoveredNode = hit;
        canvas.style.cursor = hit ? "pointer" : "grab";
        requestGraphRender();
      }
    }
  });

  window.addEventListener("mouseup", e => {
    if (kgState.draggingNode && !kgState.pointerMoved) {
      selectGraphNode(kgState.draggingNode, false);
    }
    kgState.draggingNode = null;
    kgState.isPanning = false;
  });

  canvas.addEventListener("wheel", e => {
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.12 : 0.89;
    kgState.zoom = Math.max(0.38, Math.min(2.8, kgState.zoom * factor));
    requestGraphRender();
  }, { passive: false });

  window.addEventListener("resize", () => {
    if (workspaceMode === "graph") {
      resizeGraphCanvas();
      requestGraphRender();
    }
  });
})();

/* ============================================================================
   MODE 3: BIM MODELER HANDOFF (CORENET X IFC+SG)
   ============================================================================ */
function populateCorenetAgencyDropdown(agencies) {
  const sel = document.getElementById("corenetAgencySelect");
  const clean = agencies.filter(a => a && a !== "All");
  sel.innerHTML = `<option value="ALL">All CORENET X Agencies</option>` +
    clean.map(a => `<option value="${esc(a)}" ${corenetAgency === a ? "selected" : ""}>${esc(a)}</option>`).join("");
}

function changeCorenetAgency(val) {
  corenetAgency = val;
  runSearch();
}

function setBimTool(tool, btn) {
  bimTool = tool;
  document.querySelectorAll("#bimToolSelector .tool-tab").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  renderBimMode();
}

function setBimSubTab(sub, btn) {
  bimSubTab = sub;
  document.querySelectorAll("#bimSubTabs .subfilter-btn").forEach(b => b.classList.remove("active"));
  if (btn) btn.classList.add("active");
  renderBimMode();
}

function filterBimByComponent(compName) {
  selectedBimComponent = selectedBimComponent === compName ? null : compName;
  if (selectedBimComponent) {
    bimSubTab = "parameters";
    document.querySelectorAll("#bimSubTabs .subfilter-btn").forEach((b, i) => b.classList.toggle("active", i === 1));
  }
  renderBimMode();
}

function renderAuthoringLine(comp) {
  const labels = {
    revit: "Autodesk Revit",
    archicad: "Graphisoft Archicad",
    tekla: "Tekla Structures",
    bentley: "Bentley OpenBuildings",
  };
  if (bimTool in labels) {
    const vals = comp[bimTool] || [];
    return `<div class="authoring-callout"><strong>${labels[bimTool]} Category / Tool:</strong> ${vals.length ? esc(vals.join(", ")) : "Standard IFC4 Export"}</div>`;
  }
  if (bimTool === "ifc4") {
    return `<div class="authoring-callout"><strong>Pure IFC4 PredefinedType / SubType:</strong> ${comp.subtypes.length ? comp.subtypes.map(s => `<span class="mono-chip">${esc(s)}</span>`).join(" ") : "Standard / NOTDEFINED"}</div>`;
  }
  const parts = [];
  if (comp.revit && comp.revit.length) parts.push(`<strong>Revit:</strong> ${esc(comp.revit.join(", "))}`);
  if (comp.archicad && comp.archicad.length) parts.push(`<strong>Archicad:</strong> ${esc(comp.archicad.join(", "))}`);
  if (comp.tekla && comp.tekla.length) parts.push(`<strong>Tekla:</strong> ${esc(comp.tekla.join(", "))}`);
  if (comp.bentley && comp.bentley.length) parts.push(`<strong>Bentley:</strong> ${esc(comp.bentley.join(", "))}`);
  return parts.length ? `<div class="authoring-callout">${parts.join(" &nbsp;·&nbsp; ")}</div>` : "";
}

function renderBimMode() {
  if (!currentData || !currentData.ifcsg) return;
  const i = currentData.ifcsg;
  const container = document.getElementById("bimContainer");
  const filterChipEl = document.getElementById("bimActiveCompFilter");

  filterChipEl.innerHTML = selectedBimComponent
    ? `<button class="btn btn-sm" onclick="filterBimByComponent(${jsAttr(selectedBimComponent)})">Filtering Component: <strong>${esc(selectedBimComponent)}</strong> ✕</button>`
    : "";

  if (bimSubTab === "components") {
    let comps = i.components || [];
    if (["revit", "archicad", "tekla", "bentley"].includes(bimTool)) {
      const toolFiltered = comps.filter(c => (c[bimTool] || []).length > 0);
      if (toolFiltered.length) comps = toolFiltered;
    }
    if (!comps.length) {
      container.innerHTML = `<div class="empty-state">No matching CORENET X BIM components for this search.</div>`;
      return;
    }
    container.innerHTML = `
      <div class="bim-comp-grid">
        ${comps.map(c => `
          <div class="bim-comp-card ${selectedBimComponent === c.component ? 'selected-comp' : ''}">
            <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
              <h4 style="margin:0;font-size:15.5px;font-weight:700;">${esc(c.component)}</h4>
              ${c.vector_match ? `<span class="ag-badge emerald" title="Semantic Code-to-BIM Alignment">Code Match ${Math.round(c.vector_match * 100)}%</span>` : ""}
            </div>
            <div class="badge-row">
              ${c.ifc_entities.map(e => `<span class="mono-chip">${esc(e)}</span>`).join("")}
              ${c.agencies.map(a => `<span class="ag-badge ${a === 'SCDF' ? 'coral' : (a === 'BCA' ? 'sky' : (a === 'LTA' ? 'violet' : 'neutral'))}">${esc(a)}</span>`).join("")}
            </div>
            <div style="font-size:12.5px;color:var(--ink-secondary);">
              <strong>CORENET X Property Sets:</strong>
              ${c.property_sets.length ? c.property_sets.map(p => `<span class="mono-chip">${esc(p)}</span>`).join(" ") : "Native IFC4 Attributes"}
            </div>
            ${renderAuthoringLine(c)}
            <div style="margin-top:auto;padding-top:6px;display:flex;justify-content:space-between;align-items:center;">
              <span style="font-size:12px;color:var(--ink-muted);">${c.param_count} required parameters (${esc(c.disciplines.join(", "))})</span>
              <button class="btn btn-sm" onclick="filterBimByComponent(${jsAttr(c.component)})">Inspect Parameters →</button>
            </div>
          </div>
        `).join("")}
      </div>
    `;
  } else if (bimSubTab === "parameters") {
    let params = i.parameters || [];
    if (selectedBimComponent) {
      params = params.filter(p => p.component === selectedBimComponent);
    }
    const qLow = paramSearchFilter.trim().toLowerCase();
    const visibleParams = qLow
      ? params.filter(p => `${p.component} ${p.parameter} ${p.ifc_entity} ${p.property_set} ${p.property_name} ${p.accepted_values}`.toLowerCase().includes(qLow))
      : params;

    container.innerHTML = `
      <div style="margin-bottom:12px;display:flex;gap:10px;align-items:center;">
        <input
          type="text"
          value="${esc(paramSearchFilter)}"
          placeholder="Filter parameters by property name, Property Set, IFC entity, or allowed value…"
          oninput="paramSearchFilter = this.value; renderBimMode();"
          style="flex:1;max-width:520px;padding:9px 13px;border-radius:9px;border:1px solid var(--border-strong);background:var(--surface);color:var(--ink);font-family:inherit;font-size:13.5px;"
        />
        <span style="font-size:12.5px;color:var(--ink-muted);">Showing ${visibleParams.length} of ${params.length} parameters</span>
      </div>
      ${visibleParams.length ? `
        <div class="md-table-wrap" style="background:var(--surface);">
          <table class="studio-table">
            <thead>
              <tr>
                <th>Agency &amp; Discipline</th>
                <th>BIM Component</th>
                <th>IFC4 Entity &amp; SubType</th>
                <th>CORENET X Property (Click to Copy)</th>
                <th>Data Type &amp; Accepted Values</th>
              </tr>
            </thead>
            <tbody>
              ${visibleParams.map(p => {
                const fullProp = p.property_set ? `${p.property_set}.${p.property_name}` : p.property_name;
                const agCls = p.agency === "SCDF" ? "coral" : (p.agency === "BCA" ? "sky" : (p.agency === "LTA" ? "violet" : "neutral"));
                return `
                  <tr>
                    <td>
                      <span class="ag-badge ${agCls}">${esc(p.agency)}</span>
                      <div style="font-size:11.5px;color:var(--ink-muted);margin-top:3px;">${esc(p.discipline)}</div>
                    </td>
                    <td>
                      <strong>${esc(p.component)}</strong>
                      <div style="font-size:12px;color:var(--ink-secondary);">${esc(p.parameter)}</div>
                    </td>
                    <td>
                      <span class="mono-chip">${esc(p.ifc_entity)}</span>
                      ${p.ifc_subtypes && p.ifc_subtypes !== "N.A" ? `<div style="font-size:11px;color:var(--ink-muted);margin-top:3px;">${esc(p.ifc_subtypes)}</div>` : ""}
                    </td>
                    <td>
                      <button class="mono-chip" style="cursor:pointer;" onclick="navigator.clipboard.writeText(${jsAttr(fullProp)}); showToast(${jsAttr('Copied ' + fullProp)});" title="Click to copy property path">
                        ${esc(fullProp)} 📋
                      </button>
                    </td>
                    <td>
                      <span style="font-weight:600;">${esc(p.property_type)}${p.property_unit ? ` (${esc(p.property_unit)})` : ""}</span>
                      ${p.accepted_values ? `<div style="font-size:12px;color:var(--emerald-ink);margin-top:3px;">${esc(p.accepted_values)}</div>` : ""}
                    </td>
                  </tr>
                `;
              }).join("")}
            </tbody>
          </table>
        </div>
      ` : `<div class="empty-state">No parameters match your filter.</div>`}
    `;
  } else if (bimSubTab === "spaces") {
    const sv = i.space_values || [];
    if (!sv.length) {
      container.innerHTML = `<div class="empty-state">No specific controlled IfcSpace values required for this query. Try searching "toilet", "parking", "staircase", or "lift".</div>`;
      return;
    }
    container.innerHTML = `
      <div class="md-table-wrap" style="background:var(--surface);">
        <table class="studio-table">
          <thead>
            <tr>
              <th>IfcSpace Property</th>
              <th>Allowed CORENET X Value (Click to Copy)</th>
              <th>Applicable Development Use</th>
            </tr>
          </thead>
          <tbody>
            ${sv.map(v => `
              <tr>
                <td><span class="mono-chip">${esc(v.property)}</span></td>
                <td>
                  <button class="mono-chip" style="cursor:pointer;font-weight:700;" onclick="navigator.clipboard.writeText(${jsAttr(v.value)}); showToast(${jsAttr('Copied Space Value: ' + v.value)});">
                    ${esc(v.value)} 📋
                  </button>
                </td>
                <td style="color:var(--ink-secondary);">${esc(v.development_use || "All building uses")}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      </div>
    `;
  }
}

/* ============================================================================
   MARKDOWN CHECKLIST EXPORTERS (WITH CLEAN TOAST NOTIFICATION)
   ============================================================================ */
function formatThresholdPlainText(t, unit) {
  if (!t || typeof t !== "object") return "";
  return Object.entries(t).map(([k, v]) => {
    if (typeof v === "boolean") return v ? humanizeKey(k) : null;
    if (Array.isArray(v)) return `${humanizeKey(k)}: ${v.join(" × ")}${k.endsWith("_mm") ? " mm" : ""}`;
    return `${humanizeKey(k)}: ${v}${k.endsWith("_mm") ? " mm" : (unit === "mm" ? " mm" : "")}`;
  }).filter(Boolean).join("; ");
}

function copyChecklistMarkdown() {
  if (!currentData) return;
  const d = currentData.design;
  const i = currentData.ifcsg;
  const lines = [
    `# Singapore BIM Compliance Checklist — "${currentData.query}"`,
    "",
    "## 1. Regulatory Design Requirements",
    ...(d.bridge_checks || []).map(c =>
      `- **[${c.authority} Clause ${c.code_ref}] ${c.title}**: ${formatThresholdPlainText(c.threshold, c.unit)} (${c.ifc_class})`
    ),
    ...(d.bca_clauses || []).slice(0, 5).map(c =>
      `- **[BCA Accessibility 2025 · ${c.title}]** (p. ${(c.pages || []).join(", ")}): ${c.description.slice(0, 220)}`
    ),
    ...(d.ad_clauses || []).slice(0, 5).map(c =>
      `- **[BCA Approved Document V7.08 · ${c.title}]** (p. ${(c.pages || []).join(", ")}): ${c.description.slice(0, 220)}`
    ),
    ...(d.lta_clauses || []).slice(0, 5).map(c =>
      `- **[LTA Vehicle Parking · ${c.title}]** (p. ${(c.pages || []).join(", ")}): ${c.description.slice(0, 220)}`
    ),
    ...(d.scdf_clauses || []).slice(0, 5).map(c =>
      `- **[SCDF Fire Code 2023 · ${c.title}]** (p. ${(c.pages || []).join(", ")}): ${c.description.slice(0, 220)}`
    ),
    "",
    "## 2. CORENET X BIM Modeler Handoff (IFC+SG)",
    ...(i.components || []).slice(0, 8).map(c =>
      `- **${c.component}** → IFC4: \`${c.ifc_entities.join(", ")}\` | Property Sets: \`${c.property_sets.join(", ") || "Native"}\` | Agencies: ${c.agencies.join(", ")}`
    ),
  ];
  navigator.clipboard.writeText(lines.join("\n"));
  showToast("✓ Copied full Multi-Code + BIM Compliance Checklist to clipboard");
}

function copyBimChecklistOnly() {
  if (!currentData) return;
  const i = currentData.ifcsg;
  const lines = [
    `# CORENET X BIM Modeler Handoff — "${currentData.query}" (Tool Lens: ${bimTool.toUpperCase()})`,
    "",
    "## Required IFC4 Components & Authoring Mapping",
    ...(i.components || []).slice(0, 10).map(c =>
      `- **${c.component}**: \`${c.ifc_entities.join(", ")}\` | SubTypes: \`${c.subtypes.join(", ") || "Standard"}\` | Psets: \`${c.property_sets.join(", ") || "Native"}\` | Revit: ${c.revit.join(", ") || "Standard"} | Archicad: ${c.archicad.join(", ") || "Standard"}`
    ),
    "",
    "## Key Property Set Parameters",
    ...(i.parameters || []).slice(0, 25).map(p =>
      `- \`${p.property_set ? p.property_set + "." + p.property_name : p.property_name}\` (${p.ifc_entity}, ${p.agency}): ${p.property_type}${p.accepted_values ? " — Allowed: " + p.accepted_values : ""}`
    ),
  ];
  navigator.clipboard.writeText(lines.join("\n"));
  showToast("✓ Copied CORENET X BIM Handoff Checklist to clipboard");
}

/* ============================================================================
   SUBTLE BACKGROUND INDEXER CHECK (ONLY SHOWN WHEN ACTIVELY RUNNING!)
   ============================================================================ */
async function pollIndexStatus() {
  try {
    const res = await fetch("/api/index-status?scope=scdf");
    const st = await res.json();
    const pill = document.getElementById("activeIndexerPill");
    const txt = document.getElementById("activeIndexerText");
    if (!st || st.state === "not_started" || st.state === "complete") {
      pill.style.display = "none";
      return;
    }
    pill.style.display = "inline-flex";
    txt.textContent = st.state === "error"
      ? `SCDF Indexer paused (${st.pct || 0}%)`
      : `Indexing SCDF Fire Code (${st.pct || 0}%)`;
  } catch (_) {}
}

initTheme();
runSearch();
pollIndexStatus();
setInterval(pollIndexStatus, 5000);
</script>
</body>
</html>
"""


def make_handler(store):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, content_type):
            data = body.encode("utf-8") if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                self._send(200, HTML_PAGE, "text/html; charset=utf-8")
                return
            if parsed.path == "/api/search":
                qs = parse_qs(parsed.query)
                query = qs.get("q", [""])[0]
                agency = qs.get("agency", ["ALL"])[0]
                payload = store.search(query, agency_filter=agency)
                self._send(200, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")
                return
            if parsed.path == "/api/entity":
                qs = parse_qs(parsed.query)
                scope = qs.get("scope", [""])[0]
                title = qs.get("title", [""])[0]
                rec = store.lookup_entity(scope, title)
                if rec:
                    self._send(200, json.dumps(rec, ensure_ascii=False), "application/json; charset=utf-8")
                else:
                    self._send(404, json.dumps({"error": "Entity not found"}), "application/json; charset=utf-8")
                return
            if parsed.path == "/api/health":
                self._send(200, json.dumps({"ok": True, "stats": store.stats}), "application/json; charset=utf-8")
                return
            if parsed.path == "/api/index-status":
                qs = parse_qs(parsed.query)
                scope = qs.get("scope", ["scdf"])[0]
                st = read_index_status(scope)
                st["ascii_bar"] = ascii_bar(st["pct"], width=32)
                self._send(200, json.dumps(st, ensure_ascii=False), "application/json; charset=utf-8")
                return
            self._send(404, "Not found", "text/plain; charset=utf-8")

        def log_message(self, format, *args):
            return

    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    store = ComplianceStore()
    server = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    print(f"SG BIM Compliance Workbench running at http://{args.host}:{args.port}", flush=True)
    print(
        f"Loaded BCA ({store.stats['bca_pages']} pages, {store.stats['bca_entities']} entities) "
        f"+ IFC+SG ({store.stats['ifcsg_components']} components, {store.stats['ifcsg_parameters']} parameters).",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()


if __name__ == "__main__":
    main()
