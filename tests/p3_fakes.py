"""Stand-ins for Hitaksh's P3 pieces until they land (Tasks 3.3 and 3.5).

- `CaseReport` mirrors spec §5.7 field for field (the real one goes in
  fraudlens/agent/report_schema.py).
- `add_fake_p3_tools(server)` adds `search_regulations` and `draft_report` to a built
  `fraudlens-tools` server with P3's signatures: `case_id` first, a fixed two-clause corpus,
  and `draft_report` that validates, checks citations, inserts into `reports` with
  valid/errors and returns {"report_id"} or {"errors"}.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from fraudlens import db

Typology = Literal[
    "FAN-OUT", "FAN-IN", "GATHER-SCATTER", "SCATTER-GATHER", "CYCLE", "RANDOM", "BIPARTITE",
    "STACK", "NONE", "UNCLEAR",
]


class TimelineEvent(BaseModel):
    ts: str
    event: str
    evidence_ref: str


class NetworkView(BaseModel):
    nodes: list[str]
    edges: list[list[str]]
    highlighted_patterns: list[str]


class KycMismatch(BaseModel):
    observed: str
    declared: str
    assessment: str


class Citation(BaseModel):
    clause_id: str
    quote: str = Field(max_length=300)
    supports: str


class CaseReport(BaseModel):
    summary: str
    timeline: list[TimelineEvent]
    network: NetworkView
    typology: Typology
    typology_rationale: str
    kyc_mismatch: KycMismatch
    citations: list[Citation]
    recommendation: Literal["escalate", "close", "needs_more_info"]
    mule_hold_suggested: bool
    confidence: Literal["low", "medium", "high"]
    confidence_score: float = Field(ge=0, le=1)
    evidence_refs: list[str]

    @model_validator(mode="after")
    def _escalate_needs_citation(self):
        if self.recommendation == "escalate" and not self.citations:
            raise ValueError("escalate requires at least one citation")
        return self


CLAUSES = {
    "PMLR2005:R8(2)": (
        "The reporting entity shall furnish the information referred to in clause (D) of "
        "sub-rule (1) of rule 3 promptly to the Director."
    ),
    "KYCDIR2025:S12": (
        "Regulated entities shall carry out ongoing due diligence of customers to ensure that "
        "their transactions are consistent with their knowledge about the customers."
    ),
}


def check_fake_citations(citations: list[Citation]) -> list[dict]:
    errors = []
    for i, c in enumerate(citations):
        text = CLAUSES.get(c.clause_id)
        if text is None:
            errors.append({"index": i, "clause_id": c.clause_id, "kind": "unknown_clause"})
        elif " ".join(c.quote.split()) not in " ".join(text.split()):
            errors.append({"index": i, "clause_id": c.clause_id, "kind": "quote_not_found"})
    return errors


def add_fake_p3_tools(server, database_url: str):
    @server.tool(structured_output=False)
    def search_regulations(
        case_id: int, query: str, k: int = 5, doc_filter: list[str] | None = None
    ) -> str:
        """Search current Indian AML regulations; returns clauses with clause_id and text."""
        hits = [
            {"clause_id": cid, "doc_id": cid.split(":")[0], "text": text, "status": "current"}
            for cid, text in CLAUSES.items()
            if not doc_filter or cid.split(":")[0] in doc_filter
        ]
        return json.dumps(hits[: max(1, min(k, 8))])

    @server.tool(structured_output=False)
    def draft_report(case_id: int, report: CaseReport) -> str:
        """Validate and save the case report. Returns report_id, or errors to fix."""
        errors = check_fake_citations(report.citations)
        with db.connect(database_url, autocommit=True) as conn:
            (report_id,) = conn.execute(
                "INSERT INTO reports (case_id, body, valid, errors) VALUES (%s, %s, %s, %s)"
                " RETURNING id",
                [case_id, report.model_dump_json(), not errors, json.dumps(errors)],
            ).fetchone()
        if errors:
            return json.dumps({"errors": errors})
        return json.dumps({"report_id": report_id})

    return server


def valid_report(**overrides) -> dict:
    body = {
        "summary": "Fan-in of many small credits followed by a large debit.",
        "timeline": [{"ts": "2022-09-10T09:00:00", "event": "12 credits", "evidence_ref": "1"}],
        "network": {"nodes": ["SUBJECT"], "edges": [], "highlighted_patterns": ["fan_in"]},
        "typology": "FAN-IN",
        "typology_rationale": "Twelve senders into one account within a day.",
        "kyc_mismatch": {"observed": "high", "declared": "low", "assessment": "mismatch"},
        "citations": [
            {
                "clause_id": "PMLR2005:R8(2)",
                "quote": "promptly to the Director",
                "supports": "STR timing",
            }
        ],
        "recommendation": "escalate",
        "mule_hold_suggested": True,
        "confidence": "medium",
        "confidence_score": 0.7,
        "evidence_refs": ["1"],
    }
    body.update(overrides)
    return body


__all__ = ["CaseReport", "ValidationError", "add_fake_p3_tools", "valid_report"]
